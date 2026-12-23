"""Encrypted storage of secrets entered on the screen (TASK-091: text-AI connection keys).

* Fernet (AES-128-CBC + HMAC-SHA256, `cryptography`). The key comes from `.env NTS_SECRET_KEY` (any long string – a
  Fernet key is derived with SHA-256) or, without it, from `data/secret.key` (created on first use, mode 600).
* Losing the key file / changing NTS_SECRET_KEY makes stored secrets unreadable: `decrypt` returns None and the
  connection behaves as "no key" (the user enters the key again). Nothing is ever written in clear text.
* `mask` is the only form a secret leaves the server in (screen, API answers, logs, notifications).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

KEY_FILE = "secret.key"
_cache: dict[str, bytes] = {}


def _fernet(settings):
    from cryptography.fernet import Fernet
    return Fernet(_key(settings))


def _key(settings) -> bytes:
    env = (getattr(settings, "nts_secret_key", "") or "").strip()
    if env:
        return base64.urlsafe_b64encode(hashlib.sha256(env.encode()).digest())
    path = Path(settings.data_dir) / KEY_FILE
    k = str(path)
    if k in _cache and path.exists():
        return _cache[k]
    if not path.exists():
        from cryptography.fernet import Fernet
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(Fernet.generate_key())
        except FileExistsError:   # another process made it at the same moment
            pass
    key = path.read_bytes().strip()
    _cache[k] = key
    return key


def key_source(settings) -> str:
    return "env" if (getattr(settings, "nts_secret_key", "") or "").strip() else "file"


def encrypt(settings, value: dict) -> str:
    return _fernet(settings).encrypt(json.dumps(value, ensure_ascii=False).encode()).decode()


def decrypt(settings, token: str | None) -> dict | None:
    if not token:
        return None
    try:
        from cryptography.fernet import InvalidToken
        try:
            return json.loads(_fernet(settings).decrypt(token.encode()).decode())
        except (InvalidToken, ValueError):
            return None
    except Exception:  # noqa: BLE001 – an unreadable key file is "no key", never a crash
        return None


def mask(value: str | None) -> str | None:
    """'nvapi-abcdef…wxyz' → 'nvap…wxyz' (front 4, back 4; short values show the last 2 only)."""
    v = (value or "").strip()
    if not v:
        return None
    if len(v) < 12:
        return "…" + v[-2:]
    return f"{v[:4]}…{v[-4:]}"
