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


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def normalize_recovery(code: str) -> str:
    return "".join(ch for ch in code.lower() if ch.isalnum())


def new_recovery_codes(n=8):
    out = []
    for _ in range(n):
        raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(10))
        out.append(f"{raw[:5]}-{raw[5:]}")
    return out


# ---------- this computer's identity (outside the project folder, so copying the folder
# ---------- to another computer does not copy the trust) ----------
def device_file() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home())
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "workana-bot" / "device.json"


def _read_device():
    try:
        d = json.loads(device_file().read_text(encoding="utf-8"))
        return d if d.get("id") and d.get("secret") else None
    except Exception:
        return None


class Vault:
    def __init__(self, data_key: bytes, header: dict, data: dict):
        self._dk = data_key
        self._header = header
        self.data = data
        self._lock = threading.RLock()  # the web interface and the bot share one vault

    # ---------- open / create ----------
    @staticmethod
    def exists():
        return VAULT_PATH.exists()

    @staticmethod
    def _read_header():
        header = json.loads(VAULT_PATH.read_text(encoding="utf-8"))
        if header.get("version") != VERSION:
            raise SystemExit(f"vault.json has an unsupported version: {header.get('version')}")
        return header

    @classmethod
    def create(cls, password: str, totp_secret: str, recovery_codes):
        dk = AESGCM.generate_key(bit_length=256)
        kdf = {"name": "scrypt", **SCRYPT, "salt": _b64e(os.urandom(16))}
        header = {"version": VERSION, "kdf": kdf, "wrapped_key": _seal(_derive(password, kdf), dk, AAD_KEY)}
        data = {
            "secrets": {},
            "totp_secret": totp_secret,
            "totp_last_step": 0,
            "recovery_hashes": [_sha256(normalize_recovery(c)) for c in recovery_codes],
            "trusted_devices": [],
            "settings": {"require_2fa_every_start": False},
            "created": _now(),
        }
        v = cls(dk, header, data)
        v._write()
        return v

    @classmethod
    def unlock(cls, password: str):
        header = cls._read_header()
        try:
            dk = _open(_derive(password, header["kdf"]), header["wrapped_key"], AAD_KEY)
        except InvalidTag:
            raise WrongPassword()
        try:
            data = json.loads(_open(dk, header["data"], AAD_DATA))
        except InvalidTag:
            raise SystemExit("vault.json is damaged or was modified. Restore it from a backup or run setup again.")
        return cls(dk, header, data)

    def same_key(self, other: "Vault") -> bool:
        return hmac.compare_digest(self._dk, other._dk)

    # ---------- writing (always re-read first, so two running copies don't undo each other) ----------
    def _reload(self):
        if VAULT_PATH.exists():
            self._header = self._read_header()
            self.data = json.loads(_open(self._dk, self._header["data"], AAD_DATA))

    def _write(self):
        self._header["data"] = _seal(self._dk, json.dumps(self.data).encode("utf-8"), AAD_DATA)
        _write_private(VAULT_PATH, json.dumps(self._header, indent=1))
