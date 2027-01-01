# Pishi Bale clients — Mac / Windows / Android Termux 🐱

Sender/receiver for files through Bale, even without international
internet (only `tapi.bale.ai` is needed). Files are **always encrypted
in transit** (PENC1: name + content), uploaded only to the Bale archive
group, optionally forwarded by the server to Telegram. Large files are
split into 15MB encrypted parts + encrypted manifest and reassembled
with sha256 checks. Progress bars, resume (`.partial`), duplicate log,
download-by-code, and reliable sequential mailbox acks are included.

## Install

- **Mac:** `../pishi-bale.sh` (bash)
- **Windows:** `pishi-bale.ps1` / drag files onto `pishi-bale.bat`
  (needs Python 3 from python.org, "Add python.exe to PATH")
- **Android Termux:** `pkg install python`, `termux-setup-storage`,
  then `./pishi-bale-termux.sh`

Windows/Termux share the stdlib-only core `pishi_bale.py`.
Set your own IDs first (placeholders in the scripts):
`PISHI_BALE_CHAT`, `PISHI_BALE_ARCHIVE_CHAT` env vars, or edit the
constants. The bot token is asked once and stored locally
(`%APPDATA%\pishi-bale` on Windows, `~/.config/pishi-bale` elsewhere),
never inside the scripts.

## Use

```
send [--to bale|telegram|both] <file>...   # asks: 1 Bale 2 Telegram 3 both
receive [--once]                           # receiver menu / one check
login                                      # Bale account login (see below)
auto [--once]                              # auto-decrypt daemon
decrypt "🔐 ENC2:..."                      # decrypt a mirror message
pubkey                                     # register mirror public key
```

## Secure Bale account login

`login` opens `web.bale.ai` in your browser. You log in with your own
Bale account **only inside Bale itself** — the script never asks for,
sees, stores or sends your phone number, login code or password, and
never reads browser cookies/session. Download encrypted files/messages
from the bot chat there; `auto` (or the Mac `web` watcher) finds them
in Downloads and decrypts them automatically.

## Mandatory mirror encryption (ENC2)

Mirror text encryption is **mandatory and cannot be turned off**.
Each client derives an X25519 key pair from **bot token + salt**
(PBKDF2-HMAC-SHA256, 200k rounds). Only the salt + **public key** are
registered with the server (`PISHIPUB` mailbox); the **private key
never leaves the device** and is re-derived from token+salt.
The server encrypts every mirrored message to that public key with an
ephemeral X25519 key pair per message (`🔐 ENC2:...`, encrypt-then-MAC).
Clients auto-decrypt in `auto` mode; manually: `decrypt "ENC2:..."`.
Keep your bot token + `mirror-salt` file safe: without them ENC2
messages cannot be read.
