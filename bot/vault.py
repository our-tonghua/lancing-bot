"""Encrypted storage for the bot's keys, 2FA settings and Workana login session.

vault.json (binary values are base64):
  kdf          scrypt settings and a random salt for the master password
  wrapped_key  a random 256-bit data key, encrypted with the key derived from the password
  data         keys and tokens, the 2FA secret, recovery-code hashes, trusted computers,
               encrypted with the data key (AES-256-GCM, which also detects any tampering)
session.enc   the Workana browser session (login cookies), encrypted with the same data key

Changing the master password only re-encrypts `wrapped_key`, so a bot that is already
running keeps working. Nothing secret is written to disk unencrypted, and secrets are never
put in environment variables (the browser process would inherit them).
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import socket
import threading
import time
from datetime import datetime
from pathlib import Path

import pyotp
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .config import DATA as ROOT

VAULT_PATH = ROOT / "vault.json"
SESSION_PATH = ROOT / "session.enc"
VERSION = 1
SCRYPT = {"n": 2 ** 17, "r": 8, "p": 1}  # 128 MiB of memory and ~0.5 s per password guess
AAD_KEY = b"workana-bot/key/v1"
AAD_DATA = b"workana-bot/data/v1"
AAD_SESSION = b"workana-bot/session/v1"

KNOWN_KEYS = {
    "anthropic_api_key": "Anthropic API key",
    "humanizer_api_key": "Humanizer API key",
    "telegram_bot_token": "Telegram alert bot token",
    "email_app_password": "Email app password",
    "telegram_api_id": "Telegram API ID",
    "telegram_api_hash": "Telegram API hash",
    "freelancer_oauth_token": "Freelancer.com access token",
}
KEY_HINTS = {
    "telegram_bot_token": "optional: your own bot from @BotFather, for alerts",
    "email_app_password": "only for forwarding Workana emails",
    "telegram_api_id": "from my.telegram.org, for reading the job channel",
    "telegram_api_hash": "from my.telegram.org",
    "humanizer_api_key": "optional",
    "freelancer_oauth_token": "optional: only to bid on Freelancer.com",
}
RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i


class WrongPassword(Exception):
    pass


def _b64e(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _b64d(s: str) -> bytes:
    return base64.b64decode(s)


def _derive(password: str, kdf: dict) -> bytes:
    if kdf.get("name") != "scrypt":
        raise SystemExit(f"Unsupported key derivation: {kdf.get('name')}")
    return Scrypt(salt=_b64d(kdf["salt"]), length=32, n=kdf["n"], r=kdf["r"], p=kdf["p"]).derive(
        password.encode("utf-8"))


def _seal(key: bytes, plaintext: bytes, aad: bytes) -> dict:
    nonce = os.urandom(12)
    return {"nonce": _b64e(nonce), "ct": _b64e(AESGCM(key).encrypt(nonce, plaintext, aad))}


def _open(key: bytes, box: dict, aad: bytes) -> bytes:
    return AESGCM(key).decrypt(_b64d(box["nonce"]), _b64d(box["ct"]), aad)


def _write_private(path: Path, text: str):
    """Atomic write, readable only by the current user (on macOS/Linux)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


