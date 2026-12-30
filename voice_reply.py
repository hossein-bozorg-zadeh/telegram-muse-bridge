#!/usr/bin/env python3
"""Optional offline Persian voice note via Piper TTS (external engine).

worker.py routes Persian voice through its engine chain
(gemini/piper/pocket); this standalone helper synthesizes with Piper
only. Piper's engine is GPL-3.0-or-later, so it is never vendored or
imported here — it runs as an external subprocess
(`python -m piper_tts`) from a separately installed venv, and no
voice model ships with this code (models carry their own licenses).
Nothing is downloaded and no text leaves the machine.

Usage: voice_reply.py --chat-id <id> [--reply-to <id>]  (text on stdin)
Env: PIPER_PYTHON (venv python with piper-tts installed) and
PIPER_MODEL (fa_IR .onnx voice model). Requires ffmpeg (libopus).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "connector"))


def piper_python() -> Path:
    return Path(os.environ.get(
        "PIPER_PYTHON", Path.home() / "piper-venv/bin/python")).expanduser()


def piper_model() -> Path:
    return Path(os.environ.get(
        "PIPER_MODEL", Path.home() / "piper-voices/fa_IR-amir-medium.onnx")).expanduser()


def piper_available() -> bool:
    return piper_python().is_file() and piper_model().is_file()


def synthesize_persian(text: str, out_ogg: Path) -> Path:
    """Synthesize Persian text to an OGG/Opus file with Piper."""
    if not piper_available():
        raise RuntimeError(
            f"Piper not installed (PIPER_PYTHON={piper_python()}, "
            f"PIPER_MODEL={piper_model()})")
    out_ogg.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_ogg.parent) as td:
        wav = Path(td) / "v.wav"
        subprocess.run(
            [str(piper_python()), "-m", "piper_tts", "-m",
             str(piper_model()), "-f", str(wav), "--", text[:1200]],
            check=True, capture_output=True, text=True, timeout=120)
        subprocess.run(["ffmpeg", "-y", "-i", str(wav), "-c:a", "libopus",
                        "-b:a", "32k", str(out_ogg)],
                       check=True, capture_output=True)
    return out_ogg


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chat-id", type=int, required=True)
    ap.add_argument("--reply-to", type=int)
    args = ap.parse_args()
    text = sys.stdin.read().strip()[:1200]
    if not text:
        print("empty text", file=sys.stderr)
        return 2
    import tg  # noqa: E402  (connector/tg.py; token via its own model)
    voice_dir = BASE / "voice"
    voice_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=voice_dir) as td:
        ogg = synthesize_persian(text, Path(td) / "v.ogg")
        result = tg.TelegramClient().send_voice(
            args.chat_id, str(ogg), reply_to_message_id=args.reply_to)
        # Track for "delete your messages" (best-effort, never fails).
        try:
            import json as _json, time as _time
            state = BASE / "state"
            if state.is_dir() and result.get("message_id"):
                with open(state / "sent_messages.jsonl", "a",
                          encoding="utf-8") as fh:
                    fh.write(_json.dumps(
                        {"chat_id": int(args.chat_id),
                         "message_id": int(result["message_id"]),
                         "ts": _time.time()}) + "\n")
        except Exception:
            pass
        print({"ok": True, "message_id": result.get("message_id")})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
