"""BidPilot web interface: http://127.0.0.1:8787, reachable only from this computer.

Security
  * listens on 127.0.0.1 only; requests with any other Host header are refused (stops DNS rebinding)
  * login = master password, plus a 2FA code on an untrusted computer (same rules as the CLI)
  * keys, Telegram login and security settings need a fresh 2FA code (valid 5 minutes)
  * session cookie: random, HttpOnly, SameSite=Strict; expires after 30 min idle / 12 h
  * every POST needs a custom header and a matching Origin (blocks cross-site requests)
  * 5 wrong passwords/codes in a row lock the login for 30 s, doubling up to 15 min
  * strict Content-Security-Policy; untrusted text (job posts, Telegram) is never inserted as HTML
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
import webbrowser
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pyotp

from . import resume, security
from .bridge import BRIDGE
from .config import DATA, DEFAULTS, EFFORTS, IN_DOCKER, ROOT, Config, data_file, load_raw, merge, resolve_path
from .freelancer import FreelancerAPI, FreelancerError
from .pricing import STRATEGIES
from .results import compute as compute_results
from .sites import NAMES
from .sites import detect as detect_site
from .engine import CLOUDFLARE_COOKIE, EDITABLE, Runner, start_feed
from .feed import FeedError, parse_source, workana_job
from .llm import (DEFAULT_BID_PROMPT, DEFAULT_REPLY_PROMPT, FILL_TOOL, LLM, PROMPT_MAX, REPLY_TOOL, draft_prompt,
                  prompt_text, reply_prompt, same_text, system_text)
from .store import Store
from .style import LENGTHS, LEVELS, MAX_WORDS, MIN_WORDS, TONES, words
from .vault import KNOWN_KEYS, Vault, WrongPassword, new_recovery_codes
from .workana import migrate_old_profile

log = logging.getLogger("web")
UI_DIR = Path(__file__).parent / "ui"
SESSION_IDLE, SESSION_MAX, ELEVATED_FOR = 30 * 60, 12 * 3600, 5 * 60
COOKIE = "bp_session"
ROUTES = []
BIG_BODIES = {"/api/profile/resume": 15_000_000, "/api/connector/poll": 6_000_000}     # a resume file of up to 10 MB, sent as base64


def route(method, pattern, auth="session"):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), auth, fn))
        return fn
    return deco


class ApiError(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


class Binary:
    def __init__(self, data, ctype):
        self.data, self.ctype = data, ctype


def qr_data_uri(secret):
    import qrcode
    import qrcode.image.svg
    uri = pyotp.TOTP(secret).provisioning_uri(name="workana-bot", issuer_name="BidPilot")
    svg = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2).to_string()
    return "data:image/svg+xml;base64," + base64.b64encode(svg).decode()


def spaced(secret):
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


# ---------------------------------------------------------------- app state
class App:
    def __init__(self, cfg_path, port, ring):
        self.cfg_path = cfg_path
        self.port = port
        self.ring = ring
        self.vault = self.runner = self.feed = self.store = None
        self.sessions = {}
        self.lock = threading.RLock()
        self.failures = 0
        self.locked_until = 0.0
        self.pending_totp = None
        ports = {str(port)} | {x.strip() for x in os.environ.get("BIDPILOT_PUBLIC_PORT", "").split(",") if x.strip()}
        self.allowed_hosts = {f"{h}:{p}" for h in ("127.0.0.1", "localhost") for p in ports}
        self.server = None
        self.connector = {}          # one-time code -> what BidPilot asked the connector in your browser for

    def on_unlocked(self, vault):
        with self.lock:
            if self.vault is not None:
                return
            self.vault = vault
            self.store = Store()
            cfg = Config(self.cfg_path)
            old = migrate_old_profile(cfg.channel)
            if old and not vault.load_session():
                vault.save_session(old)
            self.runner = Runner(self.cfg_path, vault, self.store)
            self.runner.start()
            self.feed = start_feed(self.runner)

    def new_session(self):
        tok = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            self.sessions[tok] = {"created": now, "last": now, "elevated_until": 0.0}
        return tok

    def get_session(self, tok):
        with self.lock:
            s = self.sessions.get(tok)
            now = time.time()
            if not s:
                return None
            if now - s["last"] > SESSION_IDLE or now - s["created"] > SESSION_MAX:
                del self.sessions[tok]
                return None
            s["last"] = now
            return s

    def check_rate(self):
        left = self.locked_until - time.time()
        if left > 0:
            raise ApiError(429, f"Too many wrong attempts. Try again in {int(left) + 1} seconds.")

    def failed(self):
        with self.lock:
            self.failures += 1
            if self.failures >= 5:
                self.locked_until = time.time() + min(30 * 2 ** (self.failures - 5), 900)

    def succeeded(self):
        with self.lock:
            self.failures = 0

    def check_code(self, code):
        """2FA check for logged-in actions, with the same lockout as the login."""
        self.check_rate()
        ok, msg = self.vault.check_2fa(code or "")
        if not ok:
            self.failed()
            raise ApiError(401, msg or "Wrong code.")
        self.succeeded()
        return msg

    def settings_changed(self, feed_too=True):
        if self.runner:
            self.runner.request_reload()
        if feed_too and self.feed:
            # the runner reloads its settings on its next step (within a second)
            threading.Timer(1.5, self.feed.restart).start()

    def shutdown(self):
        with self.lock:
            if getattr(self, "_stopped", False):
                return
            self._stopped = True
        if self.runner:
            self.runner.shutdown()
            self.runner.join(timeout=30)
        if self.feed:
            self.feed.shutdown()


class Request:
    def __init__(self, app, sess, token, query, params):
        self.app, self.sess, self.token, self.query, self.params = app, sess, token, query, params
        self.cookies = []
        self.unsent = None        # what to do if the answer can't be delivered (the other side hung up)

    def q(self, name, default=None):
        return self.query.get(name, [default])[0]

    def set_session_cookie(self, tok):
        self.cookies.append(f"{COOKIE}={tok}; HttpOnly; SameSite=Strict; Path=/")

    def clear_session_cookie(self):
        self.cookies.append(f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")


# ---------------------------------------------------------------- HTTP plumbing
class Handler(BaseHTTPRequestHandler):
    server_version = "BidPilot"
    sys_version = ""
