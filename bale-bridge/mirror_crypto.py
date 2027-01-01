"""Mirror message encryption (stdlib only, no AES lib on this VM).

Authenticated encryption: HMAC-SHA256 in counter mode (keystream) +
encrypt-then-MAC (HMAC-SHA256 tag, verified with compare_digest).
Master key: 32 random bytes, base64 in state/mirror_key (0600).
The key is generated server-side and never shown in chat/logs.
WARNING: if state/mirror_key is lost, encrypted messages are unreadable.
Format: 🔐 ENC1:<base64url(nonce16 || tag32 || ciphertext)>
"""
from __future__ import annotations
import base64, hashlib, hmac, os, re, secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parent
KEY_PATH = ROOT / "state" / "mirror_key"
MARKER = "🔐"
_PREFIX = "ENC1:"
_RE = re.compile(r"ENC1:([A-Za-z0-9_\-=]+)")

def ensure_key(path=None):
    """Return master key bytes, generating state/mirror_key (0600) once."""
    p = Path(path) if path else KEY_PATH
    if p.exists():
        return load_key(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, base64.b64encode(key) + b"\n"); os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(p, 0o600)
    return key

def load_key(path=None):
    p = Path(path) if path else KEY_PATH
    key = base64.b64decode(p.read_text().strip())
    if len(key) != 32:
        raise ValueError("mirror key corrupt (expected 32 bytes)")
    return key

def _subkeys(master):
    return (hmac.new(master, b"mirror-enc-v1", hashlib.sha256).digest(),
            hmac.new(master, b"mirror-mac-v1", hashlib.sha256).digest())

def _keystream(enc_key, nonce, length):
    out, counter = bytearray(), 0
    while len(out) < length:
        out += hmac.new(enc_key, nonce + counter.to_bytes(8, "big"),
                        hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])

def encrypt_text(plain, key=None):
    master = key if key is not None else ensure_key()
    enc_key, mac_key = _subkeys(master)
    nonce = secrets.token_bytes(16)
    data = (plain or "").encode("utf-8")
    ct = bytes(a ^ b for a, b in zip(data, _keystream(enc_key, nonce, len(data))))
    tag = hmac.new(mac_key, b"ENC1" + nonce + ct, hashlib.sha256).digest()
    blob = base64.urlsafe_b64encode(nonce + tag + ct).decode()
    return f"{MARKER} {_PREFIX}{blob}"

def extract_cipher(text):
    m = _RE.search(text or "")
    return m.group(0) if m else None

def is_encrypted(text):
    return extract_cipher(text) is not None

def decrypt_text(text, key=None):
    """Decrypt first ENC1 token in text. Raises ValueError if invalid."""
    token = extract_cipher(text)
    if not token:
        raise ValueError("no encrypted (ENC1) text found")
    master = key if key is not None else load_key()
    enc_key, mac_key = _subkeys(master)
    try:
        raw = base64.urlsafe_b64decode(token[len(_PREFIX):].encode())
    except Exception:
        raise ValueError("ciphertext is not valid base64")
    if len(raw) < 48:
        raise ValueError("ciphertext too short")
    nonce, tag, ct = raw[:16], raw[16:48], raw[48:]
    expect = hmac.new(mac_key, b"ENC1" + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expect):
        raise ValueError("authentication failed (wrong key or tampered message)")
    data = bytes(a ^ b for a, b in zip(ct, _keystream(enc_key, nonce, len(ct))))
    return data.decode("utf-8")
