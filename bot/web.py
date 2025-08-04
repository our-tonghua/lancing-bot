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

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _headers_common(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _send(self, status, data, ctype, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self._headers_common()
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, status, obj, cookies=()):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8",
                   [("Set-Cookie", c) for c in cookies])

    def _cookie(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return None

    def _static(self, path):
        if path in ("/", "/index.html"):
            nonce = secrets.token_urlsafe(16)
            html = (UI_DIR / "index.html").read_text(encoding="utf-8").replace("{{NONCE}}", nonce)
            csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
                   "img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; base-uri 'none'; "
                   "form-action 'self'; "
                   "frame-ancestors 'none'")
            return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8",
                              [("Content-Security-Policy", csp)])
        if path == "/favicon.svg":
            return self._send(200, (UI_DIR / "favicon.svg").read_bytes(), "image/svg+xml")
        m = re.fullmatch(r"/assets/fonts/([a-z0-9-]+\.woff2)", path)
        if m and (UI_DIR / "assets" / "fonts" / m.group(1)).is_file():
            return self._send(200, (UI_DIR / "assets" / "fonts" / m.group(1)).read_bytes(), "font/woff2",
                              [("Cache-Control", "max-age=86400")])
        return self._send(404, b"Not found", "text/plain")

    def _handle(self, method):
        app = self.server.app
        if self.headers.get("Host", "") not in app.allowed_hosts:
            return self._send(403, b"Forbidden", "text/plain")
        url = urlsplit(self.path)
        path = url.path
        if method == "GET" and not path.startswith("/api/"):
            return self._static(path)
        for m, rx, auth, fn in ROUTES:
            mt = rx.match(path) if m == method else None
            if mt:
                break
        else:
            return self._json(404, {"error": "Not found"})
        if method == "POST":
            origin = self.headers.get("Origin")
            if auth == "connector":
                # BidPilot Connector, the extension in your browser: its own origin and header. What it may do is
                # limited to answering a one-time request BidPilot made (the route checks the code).
                if origin and not re.match(r"^(chrome|moz|safari-web)-extension://", origin):
                    return self._json(403, {"error": "Request from another site refused."})
                if self.headers.get("X-BidPilot-Connector") != "1":
                    return self._json(403, {"error": "Missing request header."})
            else:
                if origin and urlsplit(origin).netloc not in app.allowed_hosts:
                    return self._json(403, {"error": "Request from another site refused."})
                if self.headers.get("X-BidPilot") != "1":
                    return self._json(403, {"error": "Missing request header."})
        tok = self._cookie()
        sess = app.get_session(tok) if tok else None
        if auth == "connector":
            if app.vault is None or app.runner is None:
                return self._json(401, {"error": "BidPilot is locked. Unlock it on this computer, then try again.",
                                        "code": "locked"})
        elif auth != "public" and (sess is None or app.vault is None):
            return self._json(401, {"error": "Please log in.", "auth": False})
        if auth == "elevated" and sess["elevated_until"] < time.time():
            return self._json(403, {"error": "Confirm with a 2FA code first.", "elevate": True})
        body = {}
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if n > BIG_BODIES.get(path, 2_000_000):
                return self._json(413, {"error": "Request too large."})
            try:
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            except ValueError:
                return self._json(400, {"error": "Bad request."})
            if not isinstance(body, dict):
                return self._json(400, {"error": "Bad request."})
        req = Request(app, sess, tok, parse_qs(url.query), mt.groupdict())
        try:
            result = fn(req, body)
        except ApiError as e:
            return self._json(e.status, {"error": e.message, **e.extra}, req.cookies)
        except (FeedError, ValueError) as e:
            return self._json(400, {"error": str(e)}, req.cookies)
        except SystemExit as e:
            return self._json(400, {"error": str(e)}, req.cookies)
        except Exception as e:
            log.exception("API error on %s", path)
            return self._json(500, {"error": f"{type(e).__name__}: {e}"}, req.cookies)
        try:
            if isinstance(result, Binary):
                return self._send(200, result.data, result.ctype)
            return self._json(200, result if result is not None else {"ok": True}, req.cookies)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            if req.unsent:
                req.unsent()          # e.g. steps for your browser that never reached it go back in line
            log.debug("The answer to %s couldn't be delivered (the other side closed the connection).", path)


# ---------------------------------------------------------------- auth & setup
@route("GET", "/api/bootstrap", auth="public")
def bootstrap(req, body):
    app = req.app
    return {"vault_exists": Vault.exists(), "unlocked": app.vault is not None,
            "authenticated": req.sess is not None and app.vault is not None}


@route("POST", "/api/setup/begin", auth="public")
def setup_begin(req, body):
    if Vault.exists():
        raise ApiError(409, "BidPilot is already set up. Log in instead.")
    secret = pyotp.random_base32()
    req.app.pending_totp = {"secret": secret, "for": "setup"}
    return {"qr": qr_data_uri(secret), "key": spaced(secret)}


@route("POST", "/api/setup/verify", auth="public")
def setup_verify(req, body):
    pending = req.app.pending_totp
    if Vault.exists() or not pending or pending["for"] != "setup":
        raise ApiError(400, "Start the setup again.")
    if not pyotp.TOTP(pending["secret"]).verify(re.sub(r"\D", "", body.get("code") or ""), valid_window=1):
        raise ApiError(400, "That code doesn't match. Use the newest code from the app, and check your phone's "
                            "clock is set automatically.")
    pending["verified"] = True
    return {"ok": True}


@route("POST", "/api/setup/finish", auth="public")
def setup_finish(req, body):
    app = req.app
    if Vault.exists():
        raise ApiError(409, "BidPilot is already set up. Log in instead.")
    pending = app.pending_totp
    if not pending or pending["for"] != "setup":
        raise ApiError(400, "Start the setup again.")
    pw = body.get("password") or ""
    problem = security.password_problem(pw)
    if problem:
        raise ApiError(400, problem)
    if not pending.get("verified") and not pyotp.TOTP(pending["secret"]).verify(
            re.sub(r"\D", "", body.get("code") or ""), valid_window=1):
        raise ApiError(400, "That code doesn't match. Use the newest code from the app.")
    codes = new_recovery_codes()
    vault = Vault.create(pw, pending["secret"], codes)
    app.pending_totp = None
    for name, value in (body.get("keys") or {}).items():
        if name in KNOWN_KEYS and str(value).strip():
            vault.set_secret(name, str(value).strip())
    if body.get("trust", True):
        vault.trust_this_device()
    app.on_unlocked(vault)
    req.set_session_cookie(app.new_session())
    return {"ok": True, "recovery_codes": codes}


@route("POST", "/api/login", auth="public")
def login(req, body):
    app = req.app
    app.check_rate()
    if not Vault.exists():
        raise ApiError(409, "Set up BidPilot first.")
    try:
        v = Vault.unlock(body.get("password") or "")
    except WrongPassword:
        app.failed()
        raise ApiError(401, "Wrong password.")
    if app.vault is not None and not v.same_key(app.vault):
        app.failed()
        raise ApiError(401, "Wrong password.")
    target = app.vault or v
    trusted = target.is_trusted_device()
