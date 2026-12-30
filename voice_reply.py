#!/usr/bin/env python3
"""Optional offline Persian voice note via Piper TTS (fallback engine).

Pocket TTS (worker.py) is the primary Persian voice; this Piper route is
only used when pocket is not installed AND a Piper model is present.
Nothing is downloaded and no text leaves the machine.

Usage: voice_reply.py --chat-id <id> [--reply-to <id>]  (text on stdin)
Model: $PIPER_MODEL, else ./voice/fa_IR-amir-medium.onnx next to this
file. Requires the `piper` Python package and ffmpeg (libopus).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "connector"))


def piper_model() -> Path:
    return Path(os.environ.get(
        "PIPER_MODEL", BASE / "voice" / "fa_IR-amir-medium.onnx"))


def piper_available() -> bool:
    if not piper_model().is_file():
        return False
    try:
        import piper  # noqa: F401
    except Exception:
        return False
    return True


def synthesize_persian(text: str, out_ogg: Path) -> Path:
    """Synthesize Persian text to an OGG/Opus file with Piper."""
    if not piper_model().is_file():
        raise RuntimeError(f"Piper model not found at {piper_model()}")
    from piper import PiperVoice
    voice = PiperVoice.load(str(piper_model()))
    out_ogg.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_ogg.parent) as td:
        wav = Path(td) / "v.wav"
        with wave.open(str(wav), "wb") as wf:
            voice.synthesize_wav(text[:1200], wf)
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
        print({"ok": True, "message_id": result.get("message_id")})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
