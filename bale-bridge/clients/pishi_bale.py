#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pishi Bale sender/receiver — Windows / Android Termux / macOS / Linux 🐱

Stdlib-only Python 3. Same protocol as pishi-bale.sh (Mac):
  * files are ALWAYS encrypted in transit (PENC1, name+content in caption)
  * upload goes only to the Bale archive group; server registers the ref
    and forwards to Telegram when destination is telegram/both
  * large files: 15MB encrypted parts + encrypted manifest
  * server notification via Bale short-description mailbox with reliable
    sequential ack (PISHISEND2:<rid>:<i>/<n> -> PISHISENDACK:<rid>:<i>)
  * receiver reads the bot description mailbox (PISHIMAIL1), downloads
    directly from tapi.bale.ai with resume (.partial + Range), decrypts
  * download by code (PISHICODE), duplicate log, progress bars
  * mirror encryption is MANDATORY (ENC2): X25519 public/private key pair
    derived from bot token + salt (PBKDF2). The public key + salt are
    registered with the server (PISHIPUB); the private key never leaves
    this device and is re-derived from token+salt to decrypt ENC2 mirror
    messages:  pishi_bale.py decrypt "🔐 ENC2:..."

Config (env or first-run prompt, stored 0600 where the OS supports it):
  PISHI_BALE_TOKEN, PISHI_BALE_CHAT, PISHI_BALE_ARCHIVE_CHAT,
  PISHI_BALE_HOME (config dir), PISHI_BALE_DEST (download dir)
Placeholders below must be replaced with your own chat IDs.
"""
from __future__ import annotations
import base64, getpass, hashlib, hmac, http.client, json, os, re, secrets, subprocess, webbrowser
import sys, tempfile, time, urllib.parse, urllib.request, uuid, zlib
from pathlib import Path

BALE_CHAT = os.environ.get("PISHI_BALE_CHAT", "333333333")
BALE_ARCHIVE_CHAT = os.environ.get("PISHI_BALE_ARCHIVE_CHAT", "888888888")
CHUNK = 15 * 1024 * 1024
MAGIC = b"PENC1"

def is_termux():
    return "com.termux" in os.environ.get("PREFIX", "") or Path("/data/data/com.termux").exists()

def config_dir():
    if os.environ.get("PISHI_BALE_HOME"):
        return Path(os.environ["PISHI_BALE_HOME"])
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or str(Path.home())
        return Path(base) / "pishi-bale"
    return Path.home() / ".config" / "pishi-bale"

def dest_dir():
    if os.environ.get("PISHI_BALE_DEST"):
        return Path(os.environ["PISHI_BALE_DEST"])
    if is_termux() and (Path.home() / "storage" / "downloads").exists():
        return Path.home() / "storage" / "downloads" / "pishi"
    return Path.home() / "Downloads" / "pishi"

CFG = config_dir(); DEST = dest_dir(); PARTS = DEST / ".parts"
KEY_FILE = CFG / "mac-key"          # same name/protocol as the Mac client
PENDING = CFG / "pending-files.jsonl"
FILE_LOG = CFG / "file-log.jsonl"
SEEN = CFG / "receive-seen"
SALT_FILE = CFG / "mirror-salt"     # public salt for token+salt identity

def _chmod600(p):
    try: os.chmod(p, 0o600)
    except Exception: pass

def ensure_dirs():
    CFG.mkdir(parents=True, exist_ok=True); DEST.mkdir(parents=True, exist_ok=True)
    PARTS.mkdir(parents=True, exist_ok=True)
    try: os.chmod(CFG, 0o700)
    except Exception: pass

# ---------------- token ----------------
def get_token():
    tok = os.environ.get("PISHI_BALE_TOKEN", "").strip()
    if tok: return tok
    f = CFG / "bale-token"
    if f.exists() and f.read_text().strip():
        return f.read_text().strip()
    tok = getpass.getpass("توکن بات بله را وارد کن: ").strip()
    if not tok: raise SystemExit("توکن خالی است")
    ensure_dirs(); f.write_text(tok); _chmod600(f)
    return tok

# ---------------- file crypto (PENC1, identical to Mac/server) ----------------
def load_key():
    return base64.b64decode(KEY_FILE.read_text().strip())
def _subkeys(k):
    return (hmac.new(k, b"pishi-file-enc-v1", hashlib.sha256).digest(),
            hmac.new(k, b"pishi-file-mac-v1", hashlib.sha256).digest())
def _keystream(ek, nonce, length, start=0):
    out, c = bytearray(), start
    while len(out) < length:
        out += hmac.new(ek, nonce + c.to_bytes(8, "big"), hashlib.sha256).digest(); c += 1
    return bytes(out[:length])
def _xor(data, stream):
    return (int.from_bytes(data, "big") ^ int.from_bytes(stream, "big")).to_bytes(len(data), "big") if data else b""
def enc_bytes(data, key):
    ek, mk = _subkeys(key); nonce = secrets.token_bytes(16)
    ct = _xor(data, _keystream(ek, nonce, len(data)))
    tag = hmac.new(mk, MAGIC + nonce + ct, hashlib.sha256).digest()
    return MAGIC + nonce + tag + ct
def dec_bytes(blob, key):
    if not blob.startswith(MAGIC) or len(blob) < 53: raise ValueError("not PENC1")
    nonce, tag, ct = blob[5:21], blob[21:53], blob[53:]
    ek, mk = _subkeys(key)
    if not hmac.compare_digest(tag, hmac.new(mk, MAGIC + nonce + ct, hashlib.sha256).digest()):
        raise ValueError("authentication failed")
    return _xor(ct, _keystream(ek, nonce, len(ct)))
def enc_file(src, dest, key):
    ek, mk = _subkeys(key); nonce = secrets.token_bytes(16)
    mac = hmac.new(mk, MAGIC + nonce, hashlib.sha256); block = 0
    with open(src, "rb") as fin, open(dest, "wb") as fout:
        fout.write(MAGIC + nonce + b"\x00" * 32)
        while True:
            data = fin.read(1 << 20)
            if not data: break
            ct = _xor(data, _keystream(ek, nonce, len(data), block))
            block += (len(data) + 31) // 32; mac.update(ct); fout.write(ct)
        fout.seek(21); fout.write(mac.digest())
def dec_file(src, dest, key):
    ek, mk = _subkeys(key)
    with open(src, "rb") as f:
        head = f.read(53)
        if len(head) < 53 or not head.startswith(MAGIC): raise ValueError("not PENC1")
        nonce, tag = head[5:21], head[21:53]
        mac = hmac.new(mk, MAGIC + nonce, hashlib.sha256)
        for chunk in iter(lambda: f.read(1 << 20), b""): mac.update(chunk)
    if not hmac.compare_digest(tag, mac.digest()): raise ValueError("authentication failed")
    block = 0
    with open(src, "rb") as fin, open(dest, "wb") as fout:
        fin.seek(53)
        while True:
            data = fin.read(1 << 20)
            if not data: break
            fout.write(_xor(data, _keystream(ek, nonce, len(data), block)))
            block += (len(data) + 31) // 32
def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""): h.update(chunk)
    return h.hexdigest()
def meta_caption(meta, key):
    blob = enc_bytes(json.dumps(meta, ensure_ascii=False).encode(), key)
    return "🔐 PENC1:" + base64.urlsafe_b64encode(blob[5:]).decode()
def parse_caption(caption, key):
    m = re.search(r"PENC1:([A-Za-z0-9_\-=]+)", caption or "")
    if not m: return None
    try: return json.loads(dec_bytes(MAGIC + base64.urlsafe_b64decode(m.group(1).encode()), key).decode())
    except Exception: return None

# ---------------- mirror crypto ENC2: X25519 + token+salt (mandatory) ----------------
_P = 2**255 - 19
def _x25519(scalar_bytes, u_bytes):
    k = bytearray(scalar_bytes); k[0] &= 248; k[31] &= 127; k[31] |= 64
    n = int.from_bytes(k, "little")
    x1 = int.from_bytes(u_bytes, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in range(254, -1, -1):
        bit = (n >> t) & 1; swap ^= bit
        if swap: x2, x3 = x3, x2; z2, z3 = z3, z2
        swap = bit
        A = (x2 + z2) % _P; AA = A * A % _P; B = (x2 - z2) % _P; BB = B * B % _P
        E = (AA - BB) % _P; C = (x3 + z3) % _P; D = (x3 - z3) % _P
        DA = D * A % _P; CB = C * B % _P
        x3 = (DA + CB) ** 2 % _P; z3 = x1 * (DA - CB) ** 2 % _P
        x2 = AA * BB % _P; z2 = E * (AA + 121665 * E) % _P
    if swap: x2, x3 = x3, x2; z2, z3 = z3, z2
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, "little")
_BASE = (9).to_bytes(32, "little")
def derive_identity(token, salt):
    """Private key = PBKDF2(token, salt); public = X25519(private, base).
    Salt is public (registered with server); token/private never leave device."""
    seed = hashlib.pbkdf2_hmac("sha256", token.encode(), salt, 200_000, 32)
    return seed, _x25519(seed, _BASE)
def ensure_salt():
    ensure_dirs()
    if SALT_FILE.exists():
        return base64.b64decode(SALT_FILE.read_text().strip())
    salt = secrets.token_bytes(16)
    SALT_FILE.write_text(base64.b64encode(salt).decode()); _chmod600(SALT_FILE)
    return salt
def _enc2_keys(shared, salt):
    prk = hmac.new(salt, shared, hashlib.sha256).digest()
    ek = hmac.new(prk, b"pishi-mirror-enc2-enc\x01", hashlib.sha256).digest()
    mk = hmac.new(prk, b"pishi-mirror-enc2-mac\x01", hashlib.sha256).digest()
    return ek, mk
def encrypt_mirror(plain, recipient_public, salt):
    eph_priv = secrets.token_bytes(32); eph_pub = _x25519(eph_priv, _BASE)
    shared = _x25519(eph_priv, recipient_public)
    if shared == b"\x00" * 32: raise ValueError("bad recipient public key")
    ek, mk = _enc2_keys(shared, salt); nonce = secrets.token_bytes(16)
    data = plain.encode(); ct = _xor(data, _keystream(ek, nonce, len(data)))
    tag = hmac.new(mk, b"ENC2" + salt + eph_pub + nonce + ct, hashlib.sha256).digest()
    blob = base64.urlsafe_b64encode(salt + eph_pub + nonce + tag + ct).decode()
    return f"🔐 ENC2:{blob}"
def decrypt_mirror(text, token):
    m = re.search(r"ENC2:([A-Za-z0-9_\-=]+)", text or "")
    if not m: raise ValueError("no ENC2 text found")
    raw = base64.urlsafe_b64decode(m.group(1).encode())
    if len(raw) < 16 + 32 + 16 + 32: raise ValueError("ciphertext too short")
    salt, eph_pub, nonce, tag, ct = raw[:16], raw[16:48], raw[48:64], raw[64:96], raw[96:]
    priv, _pub = derive_identity(token, salt)
    shared = _x25519(priv, eph_pub)
    ek, mk = _enc2_keys(shared, salt)
    expect = hmac.new(mk, b"ENC2" + salt + eph_pub + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expect):
        raise ValueError("authentication failed (wrong token/salt or tampered)")
    return _xor(ct, _keystream(ek, nonce, len(ct))).decode()

# ---------------- Bale API ----------------
class Bale:
    def __init__(self, token): self.token = token
    def call(self, method, params=None):
        data = urllib.parse.urlencode(params or {}).encode()
        req = urllib.request.Request(f"https://tapi.bale.ai/bot{self.token}/{method}", data=data)
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    def short_get(self):
        try: return (self.call("getMyShortDescription").get("result") or {}).get("short_description") or ""
        except Exception: return "?"
    def short_set(self, value):
        return self.call("setMyShortDescription", {"short_description": value})
    def upload_document(self, chat_id, path, caption):
        boundary = "----pishi" + secrets.token_hex(8)
        head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption}\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{Path(path).name}\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n").encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        size = Path(path).stat().st_size
        conn = http.client.HTTPSConnection("tapi.bale.ai", timeout=300)
        conn.putrequest("POST", f"/bot{self.token}/sendDocument")
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(len(head) + size + len(tail)))
        conn.endheaders(); conn.send(head)
        sent = 0
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1 << 18)
                if not chunk: break
                conn.send(chunk); sent += len(chunk); progress("⬆️ آپلود", sent, size)
        conn.send(tail)
        resp = conn.getresponse(); body = resp.read(); conn.close()
        print()
        return json.loads(body.decode())
    def download(self, file_id, dest):
        info = self.call("getFile", {"file_id": file_id})
        path = info["result"]["file_path"]
        url = f"https://tapi.bale.ai/file/bot{self.token}/{path}"
        part = Path(str(dest) + ".partial"); have = part.stat().st_size if part.exists() else 0
        req = urllib.request.Request(url)
        if have: req.add_header("Range", f"bytes={have}-")
        with urllib.request.urlopen(req, timeout=300) as r:
            total = int(r.headers.get("Content-Length") or 0) + (have if r.status == 206 else 0)
            mode = "ab" if (have and r.status == 206) else "wb"
            got = have if mode == "ab" else 0
            with open(part, mode) as f:
                while True:
                    chunk = r.read(1 << 18)
                    if not chunk: break
                    f.write(chunk); got += len(chunk); progress("⬇️ دانلود", got, total)
        print(); part.replace(dest)

def progress(label, done, total):
    if not total: return
    pct = min(100, done * 100 // total); bar = "█" * (pct // 5) + "░" * (20 - pct // 5)
    sys.stdout.write(f"\r{label} [{bar}] {pct}% {done/1048576:.1f}/{total/1048576:.1f}MB")
    sys.stdout.flush()
def fmt(n):
    n = n or 0
    return f"{n/1048576:.1f}MB" if n >= 1048576 else f"{n/1024:.0f}KB" if n >= 1024 else f"{n}B"

# ---------------- key + public-key registration ----------------
def ensure_key_registered(bale, force=False):
    ensure_dirs()
    new = False
    if not KEY_FILE.exists() or len(KEY_FILE.read_text().strip()) < 20:
        KEY_FILE.write_text(base64.b64encode(secrets.token_bytes(32)).decode() + "\n")
        _chmod600(KEY_FILE); new = True
    fp = hashlib.sha256(load_key()).hexdigest()
    marker = CFG / "mac-key.registered"
    if force or new or not marker.exists() or marker.read_text().strip() != fp:
        print("🔐 ثبت کلید رمز فایل از راه بله…")
        bale.short_set("PISHIKEY:" + KEY_FILE.read_text().strip())
        for _ in range(15):
            time.sleep(2)
            if bale.short_get() == "": break
        marker.write_text(fp); _chmod600(marker)
        print("  ✓ کلید رمز ثبت شد")
    # Mandatory mirror encryption identity: token+salt -> X25519 key pair.
    # Only salt + public key are registered; private key is never sent.
    salt = ensure_salt(); _priv, pub = derive_identity(bale.token, salt)
    pub_marker = CFG / "mirror-pub.registered"
    pub_b64 = base64.urlsafe_b64encode(pub).decode()
    if force or not pub_marker.exists() or pub_marker.read_text().strip() != pub_b64:
        print("🔐 ثبت کلید عمومی میرور (ENC2) از راه بله…")
        bale.short_set("PISHIPUB:" + base64.urlsafe_b64encode(salt).decode() + ":" + pub_b64)
        for _ in range(15):
            time.sleep(2)
            if bale.short_get() == "": break
        pub_marker.write_text(pub_b64); _chmod600(pub_marker)
        print("  ✓ کلید عمومی ثبت شد؛ رمزنگاری میرور اجباری است (ENC2)")

# ---------------- send ----------------
def mailbox_notify(bale, file_id, caption, dest, chat_id, message_id, size):
    if not file_id: raise RuntimeError("file_id از بله نیومد")
    tok = caption.split("PENC1:", 1)[1] if "PENC1:" in caption else ""
    for attempt in range(1, 4):
        rid = secrets.token_hex(4)
        raw = json.dumps({"f": file_id, "c": tok, "d": dest,
                          "h": int(chat_id) if str(chat_id).isdigit() else chat_id,
                          "m": int(message_id) if str(message_id).isdigit() else None},
                         separators=(",", ":")).encode()
        blob = base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode()
        parts = [blob[i:i+80] for i in range(0, len(blob), 80)] or [""]
        ok = True; t0 = time.time()
        eta = 15 if dest == "bale" else 15 + size // 700000
        for idx, part in enumerate(parts, 1):
            chunk = f"PISHISEND2:{rid}:{idx}/{len(parts)}:{part}"
            ack, nak = f"PISHISENDACK:{rid}:{idx}", f"PISHISENDNAK:{rid}:{len(parts)}"
            bale.short_set(chunk); cur = ""; last = 0
            limit = 150 if idx == len(parts) else 60
            for i in range(1, limit + 1):
                time.sleep(2)
                elapsed = int(time.time() - t0)
                sys.stdout.write(f"\r   ⏳ سرور: {elapsed} ثانیه گذشته · حدود {max(0, eta-elapsed)} ثانیه مونده (تخمینی)   ")
                sys.stdout.flush()
                cur = bale.short_get()
                if cur in (ack, nak): break
                if cur != chunk and i - last >= 3:
                    bale.short_set(chunk); last = i
                elif cur == chunk and i - last >= 30:
                    bale.short_set(chunk); last = i
            if cur != ack: ok = False; break
        print("\r" + " " * 60 + "\r", end="")
        if ok:
            if bale.short_get() == f"PISHISENDACK:{rid}:{len(parts)}":
                try: bale.short_set("")
                except Exception: pass
            print("  ✓ سرور گرفت؛ فایل توی گروه آرشیو بله ثبت شد 📦" if dest == "bale"
                  else "  ✓ سرور گرفت؛ فایل رمزگشایی و به تلگرام فوروارد می‌شه")
            return
        if attempt < 3: print(f"  ↻ تأیید سرور نیومد؛ دوباره تلاش می‌کنم ({attempt}/3)…")
    raise RuntimeError("سرور درخواست رو تأیید نکرد؛ فایل توی گروه آرشیو بله هست، /files رو چک کن")

def send_one(bale, enc, caption, dest):
    resp = bale.upload_document(BALE_ARCHIVE_CHAT, enc, caption)
    doc = (resp.get("result") or {}).get("document") or {}
    mailbox_notify(bale, doc.get("file_id"), caption, dest, BALE_ARCHIVE_CHAT,
                   (resp.get("result") or {}).get("message_id"), Path(enc).stat().st_size)

def ask_destination():
    print("\n📤 این رو کجا بفرستم؟\n  1  💬  بله\n  2  ✈️  تلگرام\n  3  💬✈️  هر دو\n  b  برگشت")
    while True:
        c = input("  انتخاب ❯ ").strip()
        if c in ("1", ""): return "bale"
        if c == "2": return "telegram"
        if c == "3": return "both"
        if c.lower() in ("b", "q", "0"): return None
        print("فقط 1 یا 2 یا 3 (b برگشت)", file=sys.stderr)

def cmd_send(args):
    dest, files = None, []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("--to", "--dest") and i + 1 < len(args): dest = args[i+1]; i += 2
        elif a.startswith("--to="): dest = a[5:]; i += 1
        elif a.startswith("--dest="): dest = a[7:]; i += 1
        else: files.append(a); i += 1
    dest = {"1": "bale", "2": "telegram", "3": "both"}.get(dest, dest)
    if dest not in ("bale", "telegram", "both", None):
        print(f"مقصد نامعتبر: {dest} (bale|telegram|both)", file=sys.stderr); return 1
    if dest is None:
        dest = ask_destination() if sys.stdin.isatty() else "bale"
        if dest is None: print("لغو شد — برگشت به منو"); return 0
    if not files:
        print("📂 مسیر فایل‌ها رو بکش و بنداز همین‌جا، بعد Enter بزن (b/Enter = برگشت):")
        line = input("  ❯ ").strip()
        if line.lower() in ("", "b", "q", "0"): return 0
        import shlex; files = shlex.split(line, posix=not sys.platform.startswith("win"))
        files = [f.strip('"') for f in files]
    bale = Bale(get_token()); ensure_key_registered(bale)
    key = load_key(); origin = "termux" if is_termux() else ("windows" if sys.platform.startswith("win") else "mac")
    for name in files:
        src = Path(name.strip('"'))
        if not src.is_file(): print(f"  ✗ پیدا نشد: {src}", file=sys.stderr); continue
        group = uuid.uuid4().hex[:12]
        meta = {"name": src.name, "source": origin, "origin": origin, "dest": dest, "group": group}
        with tempfile.TemporaryDirectory() as td:
            td = Path(td); enc = td / f"{group}.penc"
            enc_file(src, enc, key)
            meta.update(size=src.stat().st_size, encrypted=True)
            caption = meta_caption(meta, key)
            print(f"  → 🔐 {src.name} ({fmt(src.stat().st_size)}) → {dest}")
            try:
                if enc.stat().st_size <= CHUNK:
                    send_one(bale, enc, caption, dest)
                else:
                    meta2 = dict(meta, sha256=sha(src))
                    parts = []
                    with open(enc, "rb") as f:
                        n = 0
                        while True:
                            data = f.read(CHUNK)
                            if not data: break
                            n += 1; p = td / f"{group}.penc.part{n:03d}"; p.write_bytes(data); parts.append(p)
                    for n, p in enumerate(parts, 1):
                        send_one(bale, p, meta_caption(dict(meta2, part=n, parts=len(parts), kind="part"), key), dest)
                    manifest = {"name": src.name, "size": src.stat().st_size, "sha256": meta2["sha256"],
                                "parts": len(parts), "chunk": CHUNK, "encrypted": True, "group": group,
                                "enc_size": enc.stat().st_size, "enc_sha256": sha(enc)}
                    mf = td / "manifest.json"; mf.write_text(json.dumps(manifest))
                    mf_enc = td / f"{group}.manifest.penc"; enc_file(mf, mf_enc, key)
                    send_one(bale, mf_enc, meta_caption(dict(meta2, kind="manifest", parts=len(parts)), key), dest)
                print(f"✅ آپلود شد: {src.name} ({fmt(src.stat().st_size)}) → {dest}")
            except Exception as e:
                print(f"  ✗ آپلود کامل نشد: {src.name}: {e}", file=sys.stderr)
    return 0

# ---------------- receive ----------------
def pending_rows():
    if not PENDING.exists(): return []
    out = []
    for line in PENDING.read_text().splitlines():
        try: out.append(json.loads(line))
        except Exception: pass
    return out
def save_pending(rows):
    ensure_dirs()
    PENDING.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)); _chmod600(PENDING)
def log_file(event, name, size, sha256=None):
    ensure_dirs()
    with open(FILE_LOG, "a") as f:
        f.write(json.dumps({"ts": time.time(), "event": event, "name": name, "size": size, "sha256": sha256}, ensure_ascii=False) + "\n")
    _chmod600(FILE_LOG)
def is_duplicate(name, size, sha256=None):
    if not name or not FILE_LOG.exists(): return False
    for line in FILE_LOG.read_text().splitlines():
        try: r = json.loads(line)
        except Exception: continue
        if r.get("event") != "downloaded": continue
        if sha256 and r.get("sha256") == sha256: return True
        if size and r.get("name") == Path(name).name and int(r.get("size") or 0) == int(size): return True
    return False
def groups(rows):
    g = {}
    for r in rows: g.setdefault((r.get("meta") or {}).get("group") or r["file_id"], []).append(r)
    return sorted(g.values(), key=lambda rs: min(r.get("date") or 0 for r in rs))
def group_info(rs):
    meta = next((r["meta"] for r in rs if r.get("meta")), {}) or {}
    return (meta.get("name") or rs[0].get("outer_name") or "file",
            meta.get("size") or sum(r.get("outer_size") or 0 for r in rs), meta)
def list_pending():
    gs = groups(pending_rows())
    if not gs: print("  (فایلی پیدا نشده)")
    for i, rs in enumerate(gs, 1):
        name, size, meta = group_info(rs)
        parts = meta.get("parts"); got = sum(1 for r in rs if (r.get("meta") or {}).get("kind") == "part")
        print(f"  {i}. 📄 {name} ({fmt(size)}) {'🔐 رمزنگاری‌شده' if meta else '🔓 بدون رمز (قدیمی)'}"
              + (f" — {got}/{parts} تکه" if parts else ""))

def poll_add(bale):
    print("  → 🔍 بررسی مستقیم از بله…"); total = 0
    seen = set(SEEN.read_text().split()) if SEEN.exists() else set()
    for _ in range(30):
        desc = (bale.call("getMyDescription").get("result") or {}).get("description") or ""
        if desc.startswith("PISHIKEYFP:"):
            fp = hashlib.sha256(load_key()).hexdigest()[:16]
            if desc != f"PISHIKEYFP:{fp}":
                print("  → 🔐 کلید سرور یکی نیست؛ دوباره ثبتش می‌کنم…"); ensure_key_registered(bale, force=True)
            break
        item = None
        if desc.startswith("PISHIMAIL1:"):
            try:
                d = json.loads(zlib.decompress(base64.urlsafe_b64decode(desc[11:].encode())).decode())
                item = {"file_id": d.get("f"), "outer_name": d.get("o"), "outer_size": d.get("s"),
                        "date": d.get("d"), "seq": d.get("q"),
                        "caption": ("🔐 PENC1:" + d["c"]) if d.get("c") else ""} if "f" in d else d
            except Exception: item = None
        if not item or not item.get("file_id"): break
        rows = pending_rows(); known = {r["file_id"] for r in rows}
        if item["file_id"] not in seen and item["file_id"] not in known:
            meta = parse_caption(item.get("caption") or "", load_key())
            if meta and meta.get("kind") in (None, "single") and is_duplicate(meta.get("name"), meta.get("size"), meta.get("sha256")):
                log_file("duplicate_skipped", meta.get("name"), meta.get("size"), meta.get("sha256"))
                print(f"♻️ تکراریه، دوباره دانلود نشد: {meta.get('name')}")
            else:
                rows.append({"file_id": item["file_id"], "outer_name": item.get("outer_name") or "file.penc",
                             "outer_size": item.get("outer_size") or 0, "date": item.get("date") or 0,
                             "caption": item.get("caption") or "", "meta": meta})
                save_pending(rows); total += 1
        bale.short_set(f"PISHIACK:{item.get('seq') or 0}")
        for _ in range(15):
            time.sleep(2)
            cur = (bale.call("getMyDescription").get("result") or {}).get("description") or ""
            if cur != desc: break
    print(f"  ✓ {total} فایل جدید پیدا شد:" if total else "  → فایل جدیدی نیست؛ لیست فایل‌های پیدا شده:")
    list_pending(); return total

def download_group(bale, idx):
    gs = groups(pending_rows())
    if not (1 <= idx <= len(gs)): print("  ✗ این فایل توی لیست نیست", file=sys.stderr); return 1
    rs = gs[idx-1]; name, size, meta = group_info(rs); encrypted = bool(meta)
    print(f"\n📥 فایل پیدا شد: {name} ({fmt(size)}) {'🔐 رمزنگاری‌شده' if encrypted else '🔓'}")
    print("  1  ⬇️  دانلود کن\n  2  🚫  دانلود نکن\n  3  ❌  کنسل (از لیست حذف شود)")
    ans = input("  انتخاب ❯ ").strip() if sys.stdin.isatty() else "1"
    if ans == "2": print(f"🚫 دانلود نشد: {name}"); return 2
    if ans == "3":
        ids = {r["file_id"] for r in rs}
        save_pending([r for r in pending_rows() if r["file_id"] not in ids])
        with open(SEEN, "a") as f: f.write(" ".join(ids) + "\n")
        print(f"❌ کنسل شد: {name}"); return 3
    ensure_dirs(); key = load_key()
    for r in rs:
        kind = (r.get("meta") or {}).get("kind")
        if kind in ("part", "manifest"): dest = PARTS / r["outer_name"]
        elif encrypted: (DEST / ".enc").mkdir(exist_ok=True); dest = DEST / ".enc" / r["outer_name"]
        else: dest = DEST / r["outer_name"]
        bale.download(r["file_id"], dest)
        with open(SEEN, "a") as f: f.write(r["file_id"] + "\n")
    group = meta.get("group"); out = None
    if encrypted and group and (PARTS / f"{group}.manifest.penc").exists():
        mf_plain = PARTS / f"{group}.manifest.json"
        dec_file(PARTS / f"{group}.manifest.penc", mf_plain, key)
        m = json.loads(mf_plain.read_text()); enc = PARTS / f"{group}.penc"
        with open(enc, "wb") as o:
            for n in range(1, m["parts"] + 1): o.write((PARTS / f"{group}.penc.part{n:03d}").read_bytes())
        if sha(enc) != m["enc_sha256"]: raise SystemExit("enc sha256 mismatch")
        out = DEST / Path(m["name"]).name; dec_file(enc, out, key)
        if sha(out) != m["sha256"]: out.unlink(missing_ok=True); raise SystemExit("sha256 mismatch")
        for n in range(1, m["parts"] + 1): (PARTS / f"{group}.penc.part{n:03d}").unlink(missing_ok=True)
        for x in (enc, mf_plain, PARTS / f"{group}.manifest.penc"): x.unlink(missing_ok=True)
    elif encrypted:
        r = rs[0]; m = parse_caption(r.get("caption") or "", key) or {}
        out = DEST / (Path(m.get("name") or Path(r["outer_name"]).stem).name or "file")
        dec_file(DEST / ".enc" / r["outer_name"], out, key)
        if m.get("sha256") and sha(out) != m["sha256"]:
            out.unlink(missing_ok=True); raise SystemExit("sha256 mismatch")
        (DEST / ".enc" / r["outer_name"]).unlink(missing_ok=True)
    else:
        out = DEST / name
    if out and out.exists():
        log_file("downloaded", out.name, out.stat().st_size, sha(out))
        print(f"✅ دانلود شد: {out.name} ({fmt(out.stat().st_size)}) → {out}")
    ids = {r["file_id"] for r in rs}
    save_pending([r for r in pending_rows() if r["file_id"] not in ids])
    return 0

def download_by_code(bale):
    code = input("  🔑 کد دانلود (۶ رقمی، b/Enter = برگشت) ❯ ").strip()
    if code.lower() in ("", "b", "0"): return 0
    if not code.isdigit(): print("کد فقط عدده حسین", file=sys.stderr); return 1
    bale.short_set(f"PISHICODE:{code}")
    before = len(groups(pending_rows()))
    for _ in range(15):
        time.sleep(3); poll_add(bale)
        if len(groups(pending_rows())) != before:
            return download_group(bale, 1)
    print("  ✗ فایلی با این کد نیومد؛ کد رو چک کن (/files توی بات)", file=sys.stderr); return 1

def cmd_receive(args):
    ensure_dirs(); bale = Bale(get_token()); ensure_key_registered(bale)
    print(f"  → گیرندهٔ مستقیم بله روشنه → {DEST}\n     🔐 فایل‌ها رمزنگاری‌شده میان و اینجا باز می‌شن")
    poll_add(bale)
    if "--once" in args: return 0
    if not sys.stdin.isatty():
        while True:
            time.sleep(5)
            try: poll_add(bale)
            except Exception: time.sleep(10)
    while True:
        count = len(groups(pending_rows()))
        print(f"\n  📥 منوی دریافت فایل → {DEST}\n  1  🔍 بررسی مستقیم از بله\n"
              f"  2  📄 فایل‌های پیدا شده ({count}) — دانلود\n  3  🔐 ثبت دوبارهٔ کلید رمز + کلید عمومی میرور\n"
              "  4  🔑 دانلود با کد\n  0  ↩️ برگشت به منوی اصلی\n  q  خروج")
        c = input("  انتخاب ❯ ").strip()
        if c == "1": poll_add(bale)
        elif c == "2":
            list_pending()
            if count:
                idx = input("  شمارهٔ فایل (a = همه، b/Enter = برگشت) ❯ ").strip()
                if idx == "a":
                    while groups(pending_rows()):
                        if download_group(bale, 1) == 2: break
                elif idx.isdigit(): download_group(bale, int(idx))
        elif c == "3": ensure_key_registered(bale, force=True)
        elif c == "4": download_by_code(bale)
        elif c in ("0", "b", "B", ""): return 0
        elif c.lower() == "q": print("بای بای 🐾"); raise SystemExit(0)

# ---------------- Bale account login (secure) + auto-decrypt ----------------
def cmd_login(args):
    """Log in with your own Bale account — securely.
    Opens web.bale.ai in your browser; phone number / login code / password
    are entered ONLY inside Bale itself. This script never asks for, sees,
    stores or sends your Bale password or login code, and never reads
    browser cookies/session. After login, use `auto` for auto-decrypt."""
    print("🌐 بله وب باز می‌شه؛ با حساب بله‌ت فقط داخل خود بله وارد شو.")
    print("   اسکریپت شماره/کد/پسورد نمی‌گیره و کوکی مرورگر رو نمی‌خونه.")
    url = "https://web.bale.ai"
    opened = False
    if is_termux():
        for cmd in (["termux-open-url", url], ["am", "start", "-a", "android.intent.action.VIEW", "-d", url]):
            try:
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); opened = True; break
            except Exception: pass
    if not opened:
        try: opened = webbrowser.open(url)
        except Exception: opened = False
    if not opened: print(f"   دستی بازش کن: {url}")
    print("   بعد از ورود، برای رمزگشایی خودکار بزن:  auto")
    return 0

def _auto_scan_downloads(token):
    """Auto-decrypt .penc files and ENC2 text files landing in Downloads."""
    dl = DEST.parent
    if not dl.exists(): return
    key = load_key() if KEY_FILE.exists() else None
    for f in sorted(dl.glob("*.penc")):
        if f.parent == DEST: continue
        try:
            size1 = f.stat().st_size; time.sleep(1)
            if not f.exists() or f.stat().st_size != size1 or size1 == 0: continue
            if ".part" in f.name or f.name.endswith(".manifest.penc"):
                PARTS.mkdir(parents=True, exist_ok=True); f.replace(PARTS / f.name)
                print(f"📥 تکه رسید: {f.name}"); continue
            out = DEST / (f.stem or "file")
            dec_file(f, out, key); f.unlink(missing_ok=True)
            print(f"✅ دانلود و رمزگشایی شد: {out}")
        except Exception as e:
            print(f"  ✗ رمزگشایی نشد {f.name}: {e}", file=sys.stderr)
    for f in sorted(dl.glob("*.txt")):
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
            if "ENC2:" not in text: continue
            plain = decrypt_mirror(text, token)
            out = DEST / (f.stem + ".decrypted.txt")
            out.write_text(plain, encoding="utf-8"); f.unlink(missing_ok=True)
            print(f"🔓 پیام میرور رمزگشایی شد → {out}: {plain[:120]}")
        except Exception as e:
            print(f"  ✗ رمزگشایی پیام نشد {f.name}: {e}", file=sys.stderr)

def cmd_auto(args):
    """Auto-decrypt daemon: register public key, poll Bale mailbox,
    download + decrypt files automatically, watch Downloads for .penc/ENC2."""
    ensure_dirs(); bale = Bale(get_token()); ensure_key_registered(bale)
    print(f"🤖 رمزگشایی خودکار روشنه → {DEST}  (Ctrl+C = خروج)")
    print("   🔐 میرور ENC2 با کلید خصوصی توکن+نمک روی همین دستگاه باز می‌شه")
    once = "--once" in args
    while True:
        try:
            poll_add(bale)
            while groups(pending_rows()):
                # auto-download without asking
                import builtins
                old_input = builtins.input; builtins.input = lambda *a, **k: "1"
                try: rc = download_group(bale, 1)
                finally: builtins.input = old_input
                if rc != 0: break
            _auto_scan_downloads(bale.token)
        except KeyboardInterrupt:
            print("\n❌ کنسل شد"); return 130
        except Exception as e:
            print(f"⏳ خطا، دوباره تلاش می‌کنم: {e}", file=sys.stderr)
        if once: return 0
        time.sleep(20)


def usage():
    print("🐱 pishi-bale — فرستنده و گیرندهٔ فایل از راه بله (Windows/Termux/Mac)\n"
          "  send [--to bale|telegram|both] <file>...  ارسال (مقصد: ۱ بله ۲ تلگرام ۳ هر دو)\n"
          "  <file>...                                  همان send\n"
          "  receive [--once]                           گیرنده\n"
          "  decrypt \"🔐 ENC2:...\"                     رمزگشایی پیام میرور (توکن+نمک)\n"
          "  login                                      ورود با حساب بله در مرورگر (امن، بدون پسورد در اسکریپت)\n"
          "  auto [--once]                              رمزگشایی خودکار فایل‌ها و پیام‌های میرور\n"
          "  pubkey                                     ثبت/نمایش کلید عمومی میرور")

def menu():
    while True:
        print("\n╭──────────────────────────────────────╮\n│  🐱  Pishi Bale  فرستنده و گیرندهٔ فایل  │\n╰──────────────────────────────────────╯")
        print("  1  📤 ارسال فایل (send — بکش و بنداز)\n  2  📥 دریافت فایل (receive)\n  3  🌐 ورود با حساب بله (login)\n  4  🤖 رمزگشایی خودکار (auto)\n  q  خروج")
        c = input("  انتخاب ❯ ").strip()
        if c in ("1", "send"): cmd_send([])
        elif c in ("2", "receive"): cmd_receive([])
        elif c in ("3", "login"): cmd_login([])
        elif c in ("4", "auto"): cmd_auto([])
        elif c.lower() in ("q", ""): print("بای بای 🐾"); return 0

def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try: sys.stdout.reconfigure(encoding="utf-8"); sys.stderr.reconfigure(encoding="utf-8")
    except Exception: pass
    if not argv: return menu()
    cmd, rest = argv[0], argv[1:]
    if cmd == "send": return cmd_send(rest)
    if cmd == "receive": return cmd_receive(rest)
    if cmd == "decrypt":
        text = " ".join(rest) or input("متن ENC2 ❯ ")
        print("🔓 " + decrypt_mirror(text, get_token())); return 0
    if cmd == "login": return cmd_login(rest)
    if cmd == "auto": return cmd_auto(rest)
    if cmd == "pubkey":
        bale = Bale(get_token()); ensure_key_registered(bale, force=True)
        salt = ensure_salt(); _p, pub = derive_identity(bale.token, salt)
        print("salt:", base64.urlsafe_b64encode(salt).decode())
        print("public:", base64.urlsafe_b64encode(pub).decode()); return 0
    if cmd in ("-h", "--help", "help"): usage(); return 0
    return cmd_send(argv)

if __name__ == "__main__":
    raise SystemExit(main())
