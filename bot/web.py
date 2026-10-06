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
    msg = ""
    if not trusted or target.data["settings"].get("require_2fa_every_start"):
        code = (body.get("code") or "").strip()
        if not code:
            return {"need_2fa": True, "trusted": trusted}
        ok, msg = target.check_2fa(code)
        if not ok:
            app.failed()
            raise ApiError(401, msg or "Wrong code.", need_2fa=True)
        if body.get("trust") and not trusted:
            target.trust_this_device()
    else:
        target.touch_device()
    app.succeeded()
    app.on_unlocked(v)
    req.set_session_cookie(app.new_session())
    return {"ok": True, "message": msg}


@route("POST", "/api/logout")
def logout(req, body):
    with req.app.lock:
        req.app.sessions.pop(req.token, None)
    req.clear_session_cookie()


@route("POST", "/api/quit")
def quit_app(req, body):
    app = req.app

    def _stop():
        time.sleep(0.5)
        app.shutdown()
        app.server.shutdown()
    threading.Thread(target=_stop, daemon=True).start()
    return {"ok": True}


@route("POST", "/api/unelevate")
def unelevate(req, body):
    req.sess["elevated_until"] = 0.0


@route("POST", "/api/elevate")
def elevate(req, body):
    msg = req.app.check_code(body.get("code"))
    req.sess["elevated_until"] = time.time() + ELEVATED_FOR
    return {"ok": True, "message": msg, "seconds": ELEVATED_FOR}


# ---------------------------------------------------------------- dashboard
@route("GET", "/api/state")
def state(req, body):
    app = req.app
    keys = app.vault.secrets
    r = app.runner
    feed_cfg = r.cfg.job_feed if r and r.cfg else {}
    return {
        "bot": r.snapshot() if r else {},
        "today": app.store.today(),
        "events": app.store.events(40),
        "feed": {**(app.feed.snapshot() if app.feed else {"state": "off"}),
                 "source": feed_cfg.get("source", ""), "enabled": bool(feed_cfg.get("enabled"))},
        "keys": {k: bool(keys.get(k)) for k in KNOWN_KEYS},
        "telegram_logged_in": bool(app.vault.get_private("telegram_session")),
        "elevated_for": max(0, int(req.sess["elevated_until"] - time.time())),
        "humanizer_enabled": bool(r and r.cfg and r.cfg.humanizer.get("enabled")),
        "notify_chat_set": bool(r and r.cfg and r.cfg.tg_chat_id),
        "board": app.store.board(),
        "replies_needs": app.store.replies("needs", 30),
        "reply_mode": (r.cfg.auto_reply.get("mode", "auto") if r and r.cfg else "off"),
        "reply_langs": ({k: r.cfg.auto_reply.get(k) for k in ("my_languages", "reply_language", "main_language",
                                                               "client_requests")} if r and r.cfg else {}),
        "min_score": r.cfg.filters.get("min_score", 70) if r and r.cfg else 70,
        "safety_level": r.cfg.filters.get("safety_level", 70) if r and r.cfg else 70,
        "profile_ready": _profile_ready(app),
        "connector_dir": str(ROOT / "connector"),
        "wins": [_win_out(w) for w in app.store.wins("active")][:6],
    }


def _profile_ready(app):
    p = data_file(load_raw(app.cfg_path).get("profile_file", "profile.md"))
    text = p.read_text(encoding="utf-8") if p.exists() else ""
    return "<!--" not in text and len(text.strip()) > 300


def _detail(app, p):
    ev = json.loads(p.get("evaluation") or "{}")
    draft = json.loads(p["draft"]) if p.get("draft") else None
    out = {k: p.get(k) for k in ("id", "slug", "url", "title", "score", "status", "note", "source", "created_at",
                                 "updated_at", "outcome", "outcome_at", "sent_at", "category", "scam_risk", "pool")}
    out["platform"] = p.get("platform") or "workana"
    out["site"] = NAMES.get(out["platform"], out["platform"])
    out["has_win"] = bool(app.store.win_by_pid(p["id"]))
    out["evaluation"] = ev
    out["feed_text"] = p.get("feed_text")
    out["screenshots"] = {k: (DATA / "screenshots" / f"{p['id']}-{k}.png").exists() for k in ("filled", "after-send")}
    if draft:
        meta = {f["idx"]: f for f in draft.get("form_fields", [])}
        fields = []
        for v in draft["values"]:
            f = meta.get(v["idx"], {})
            kind = f.get("kind", "text")
            display = v["value"]
            if kind == "select":
                display = next((o["text"] for o in f.get("options", []) if o["value"] == v["value"]), v["value"])
            fields.append({"idx": v["idx"], "label": f.get("label") or f.get("name") or f"Field {v['idx']}",
                           "kind": kind, "value": v["value"], "display": display, "editable": kind in EDITABLE,
                           "is_message": v["idx"] == draft.get("message_idx")})
        fields.sort(key=lambda x: (not x["is_message"], x["idx"]))
        out["draft"] = {"fields": fields, "notes": draft.get("notes", ""), "price_usd": draft.get("price_usd"),
                        "proposal_text": draft.get("proposal_text", ""), "quality": draft.get("quality") or {},
                        "needs_review": draft.get("needs_review") or "",
                        "flags": draft.get("flags") or [], "asked": bool(draft.get("asked")),
                        "suggested_price_usd": draft.get("suggested_price_usd"),
                        "portfolio_used": draft.get("portfolio_used") or []}
    return out


@route("GET", "/api/projects")
def projects(req, body):
    return {"projects": req.app.store.list(req.q("status") or None, req.q("q") or None,
                                           min(int(req.q("limit", 50)), 200), int(req.q("offset", 0)))}


@route("GET", r"/api/projects/(?P<pid>\d+)")
def project(req, body):
    p = req.app.store.get(int(req.params["pid"]))
    if not p:
        raise ApiError(404, "Not found.")
    return _detail(req.app, p)


@route("GET", "/api/review")
def review(req, body):
    st = req.app.store
    rows = [r for r in st.list("matched", limit=100) if r["status"] in ("awaiting", "dry-run", "send-failed",
                                                                          "cap-reached")]
    items = [_detail(req.app, st.get(r["id"])) for r in rows]
    items = [i for i in items if i.get("draft")]
    order = {"awaiting": 0, "send-failed": 1, "cap-reached": 2, "dry-run": 3}
    items.sort(key=lambda i: (order.get(i["status"], 9), -i["id"]))
    return {"items": items}


@route("GET", r"/api/projects/(?P<pid>\d+)/screenshot/(?P<kind>filled|after-send)")
def screenshot(req, body):
    path = DATA / "screenshots" / f"{int(req.params['pid'])}-{req.params['kind']}.png"
    if not path.exists():
        raise ApiError(404, "No screenshot.")
    return Binary(path.read_bytes(), "image/png")


@route("POST", r"/api/projects/(?P<pid>\d+)/send")
def send(req, body):
    pid = int(req.params["pid"])
    p = req.app.store.get(pid)
    if not p or not p.get("draft"):
        raise ApiError(404, "No draft for this project.")
    values = [{"idx": int(v["idx"]), "value": str(v["value"])} for v in body.get("values") or []]
    req.app.store.update(pid, note="Sending…")
    req.app.runner.command("approve", pid, values)
    return {"ok": True}


@route("POST", r"/api/projects/(?P<pid>\d+)/skip")
def skip(req, body):
    req.app.store.update(int(req.params["pid"]), status="skipped-by-you", note="Skipped by you.")


@route("POST", r"/api/projects/(?P<pid>\d+)/retry")
def retry(req, body):
    p = req.app.store.get(int(req.params["pid"]))
    if not p:
        raise ApiError(404, "Not found.")
    req.app.runner.enqueue_job({"slug": p["slug"], "url": p["url"], "source": "manual", "force": True,
                                "dry_run": bool(body.get("dry_run")), "platform": p.get("platform") or "workana"})


@route("POST", r"/api/projects/(?P<pid>\d+)/write")
def write_proposal(req, body):
    """You decided to apply: BidPilot writes the proposal whatever its checks say. It waits for you in Review
    (BidPilot never sends it by itself), with the reasons it wouldn't have picked it."""
    p = req.app.store.get(int(req.params["pid"]))
    if not p:
        raise ApiError(404, "Not found.")
    if p["status"] == "submitted":
        raise ApiError(400, "A proposal was already sent for this project.")
    req.app.runner.enqueue_job({"slug": p["slug"], "url": p["url"], "source": "manual", "force": True, "write": True,
                                "platform": p.get("platform") or "workana"})


@route("POST", "/api/apply")
def apply_link(req, body):
    link = (body.get("url") or "").strip()
    dry = bool(body.get("dry_run"))
    write = bool(body.get("write"))         # "Write a proposal": whatever the checks say, and it waits for you
    job = workana_job(link)
    if job:
        added = req.app.runner.enqueue_job({"slug": job[0], "url": job[1], "source": "manual", "force": True,
                                            "dry_run": dry, "write": write})
        return {"ok": True, "added": added}
    other = detect_site(link)
    if other:
        added = req.app.runner.enqueue_job({"slug": other["slug"], "url": other["url"], "source": "manual",
                                            "force": True, "dry_run": dry, "write": write, "platform": other["platform"]})
        return {"ok": True, "added": added}
    if re.search(r"freelancer\.[a-z.]+/projects/", link):
        token = req.app.vault.secrets.get("freelancer_oauth_token")
        if not token:
            raise ApiError(400, "Add your Freelancer.com access token in Keys & security first.")
        r = req.app.runner
        fc = (r.cfg.platforms.get("freelancer") or {}) if r and r.cfg else {}
        try:
            p = FreelancerAPI(token, fc.get("api_base") or "https://www.freelancer.com/api").project_by_url(link)
        except FreelancerError as e:
            raise ApiError(400, str(e))
        added = r.enqueue_job({"slug": p["slug"], "url": p["url"], "source": "manual", "force": True, "write": write,
                               "dry_run": dry, "platform": "freelancer", "data": p, "posted": p.get("posted")})
        return {"ok": True, "added": added}
    raise ApiError(400, "Paste a project link from Workana, Freelancer.com or 99Freelas.")


@route("POST", r"/api/projects/(?P<pid>\d+)/hired")
def mark_hired(req, body):
    p = req.app.store.get(int(req.params["pid"]))
    if not p or p["status"] != "submitted":
        raise ApiError(400, "Only a sent proposal can be marked as hired.")
    req.app.runner.command("mark_hired", p["id"])


# ---------------------------------------------------------------- results, won projects, portfolio
@route("GET", "/api/results")
def results_route(req, body):
    r = req.app.runner
    days = max(7, min(365, int(req.q("days", 90) or 90)))
    tracking = bool(r and r.cfg and r.cfg.auto_reply.get("mode", "auto") != "off")
    return compute_results(req.app.store, days, tracking)


def _win_out(w):
    out = dict(w)
    try:
        out["days_left"] = (date.fromisoformat(w.get("deadline") or "") - date.today()).days
    except ValueError:
        out["days_left"] = None
    out["site"] = NAMES.get(w.get("platform") or "workana", w.get("platform"))
    return out


@route("GET", "/api/wins")
def wins(req, body):
    return {"wins": [_win_out(w) for w in req.app.store.wins()]}


@route("POST", r"/api/wins/(?P<wid>\d+)")
def win_update(req, body):
    st = req.app.store
    w = st.win_get(int(req.params["wid"]))
    if not w:
        raise ApiError(404, "Not found.")
    f = {}
    if "status" in body:
        if body["status"] not in ("active", "delivered", "cancelled"):
            raise ApiError(400, "Status must be active, delivered or cancelled.")
        f["status"] = body["status"]
    if "deadline" in body:
        try:
            f["deadline"] = date.fromisoformat(str(body["deadline"])).isoformat()
        except ValueError:
            raise ApiError(400, "The deadline must be a date.")
        f["reminders"] = [x for x in w.get("reminders") or [] if not x.startswith("deadline") and x != "overdue"]
    if "notes" in body:
        f["notes"] = str(body["notes"] or "")[:5000]
    if "checklist" in body:
        items = body["checklist"] if isinstance(body["checklist"], list) else []
        f["checklist"] = [{"text": str(i.get("text") or "")[:300], "done": bool(i.get("done"))}
                          for i in items[:60] if isinstance(i, dict) and str(i.get("text") or "").strip()]
    if "milestones" in body:
        items = body["milestones"] if isinstance(body["milestones"], list) else []
        out = []
        for i in items[:20]:
            if not isinstance(i, dict) or not str(i.get("title") or "").strip():
                continue
            try:
                due = date.fromisoformat(str(i.get("due") or "")).isoformat()
            except ValueError:
                raise ApiError(400, "Each milestone needs a date.")
            out.append({"title": str(i["title"])[:200], "due": due, "done": bool(i.get("done"))})
        f["milestones"] = out
    if f:
        st.win_update(w["id"], **f)
    return {"win": _win_out(st.win_get(w["id"]))}


@route("GET", "/api/portfolio")
def portfolio(req, body):
    r = req.app.runner
    return {"items": req.app.store.portfolio(),
            "include_links": bool(r and r.cfg and r.cfg.portfolio.get("include_links"))}


@route("POST", "/api/portfolio")
def portfolio_save(req, body):
    title = str(body.get("title") or "").strip()[:120]
    desc = str(body.get("description") or "").strip()[:1200]
    link = str(body.get("link") or "").strip()[:400]
    tags = ", ".join(_strings(body.get("tags")))[:300]
    if not title or not desc:
        raise ApiError(400, "Give the item a title and a short description of what you did.")
    if link and not re.fullmatch(r"https?://\S+", link):
        raise ApiError(400, "The link must start with https://")
    item_id = body.get("id")
    iid = req.app.store.portfolio_save(int(item_id) if item_id else None, title, desc, link, tags)
    return {"id": iid, "items": req.app.store.portfolio()}


@route("POST", r"/api/portfolio/(?P<iid>\d+)/delete")
def portfolio_delete(req, body):
    req.app.store.portfolio_delete(int(req.params["iid"]))
    return {"items": req.app.store.portfolio()}


@route("POST", "/api/freelancer/test")
def freelancer_test(req, body):
    token = req.app.vault.secrets.get("freelancer_oauth_token")
    if not token:
        raise ApiError(400, "Add your Freelancer.com access token in Keys & security first.")
    r = req.app.runner
    fc = (r.cfg.platforms.get("freelancer") or {}) if r and r.cfg else {}
    try:
        api = FreelancerAPI(token, fc.get("api_base") or "https://www.freelancer.com/api")
        me = api.me()
        found = api.search(fc.get("query", ""), fc.get("project_types") or (), fc.get("min_avg_price") or 0,
                           fc.get("jobs") or (), limit=5)
    except FreelancerError as e:
        raise ApiError(400, str(e))
    return {"user": me.get("display_name") or me.get("username") or str(me.get("id")),
            "projects": [{"title": p["title"], "url": p["url"]} for p in found]}


@route("POST", r"/api/sites/(?P<site>workana|freelas99)/(?P<action>login-start|login-done)")
def site_login(req, body):
    if req.params["action"] == "login-start":
        req.app.runner.command("login_start", req.params["site"])
    else:
        req.app.runner.command("login_done")


@route("POST", "/api/digest/send")
def digest_send(req, body):
    req.app.runner.command("digest_now")


# ---------------------------------------------------------------- Workana connects and the autopilot
@route("POST", "/api/connects/read")
def connects_read(req, body):
    req.app.runner.command("survey_now")


@route("POST", "/api/connects/set")
def connects_set(req, body):
    """Your connects as you see them on Workana, when BidPilot can't read them."""
    weekly_left = _num(body.get("weekly_left"), 0, 10000, "Weekly connects left")
    weekly_total = _num(body.get("weekly_total"), 0, 10000, "Weekly connects per week")
    extra = _num(body.get("extra"), 0, 100000, "Extra connects")
    if weekly_left > weekly_total:
        raise ApiError(400, "Weekly connects left can't be more than the weekly total.")
    old = {}
    try:
        old = json.loads(req.app.store.kv_get("account", "") or "{}") or {}
    except ValueError:
        pass
    acc = {**{k: old[k] for k in ("level", "ranking", "plan", "plan_ends", "plan_checked_at") if old.get(k)},
           "weekly_left": weekly_left, "weekly_total": weekly_total, "extra": extra,
           "read_at": datetime.now().isoformat(timespec="seconds"), "source": "you"}
    req.app.store.kv_set("account", json.dumps(acc))
    req.app.store.add_event("info", f"Connects set by you: {weekly_left} of {weekly_total} weekly, {extra} extra.")
    return {"ok": True}


@route("POST", "/api/plan/make")
def plan_make(req, body):
    if not req.app.vault.secrets.get("anthropic_api_key"):
        raise ApiError(400, "The plan is made by Claude: add your Anthropic API key first.")
    req.app.runner.command("plan_now")


@route("POST", r"/api/bot/(?P<action>start|stop|check-now)")
def bot_control(req, body):
    req.app.runner.command({"start": "start", "stop": "stop", "check-now": "check_now"}[req.params["action"]])


@route("POST", r"/api/workana/(?P<action>login-start|login-done|logout)")
def workana_login(req, body):
    req.app.runner.command({"login-start": "login_start", "login-done": "login_done",
                            "logout": "workana_logout"}[req.params["action"]])


# ---------------------------------------------------------------- replies to clients
def _reply_out(r):
    out = dict(r)
    out["kind"] = r.get("kind") or "reply"
    out["seconds_left"] = max(0, int((r.get("send_after") or 0) - time.time())) if r.get("status") == "scheduled" else None
    out["has_preview"] = (DATA / "screenshots" / f"reply-{r['id']}-preview.png").exists()
    return out


@route("GET", "/api/replies")
def replies(req, body):
    return {"replies": [_reply_out(r) for r in req.app.store.replies(req.q("status") or None, 150)]}


@route("POST", r"/api/replies/(?P<rid>\d+)/send")
def reply_send(req, body):
    rid = int(req.params["rid"])
    r = req.app.store.reply_get(rid)
    if not r:
        raise ApiError(404, "Not found.")
    text = str(body.get("text") or r["reply"]).strip()
    if not text:
        raise ApiError(400, "The reply is empty.")
    req.app.runner.command("reply_send", rid, text)


@route("POST", r"/api/replies/(?P<rid>\d+)/skip")
def reply_skip(req, body):
    req.app.store.reply_update(int(req.params["rid"]), status="skipped", note="Skipped by you.")


@route("GET", r"/api/replies/(?P<rid>\d+)/screenshot")
def reply_shot(req, body):
    path = DATA / "screenshots" / f"reply-{int(req.params['rid'])}-preview.png"
    if not path.exists():
        raise ApiError(404, "No screenshot.")
    return Binary(path.read_bytes(), "image/png")


@route("POST", "/api/conversations/language")
def conversation_language(req, body):
    """Set (or clear, with "") the reply language for one conversation."""
    url = str(body.get("url") or "")
    if not req.app.store.conv_get(url):
        raise ApiError(404, "Unknown conversation.")
    lang = str(body.get("language") or "").lower()
    if lang and not re.fullmatch(r"[a-z]{2}", lang):
        raise ApiError(400, "Use a two-letter language code.")
    req.app.store.conv_set(url, language_override=lang or None)


@route("POST", r"/api/messages/(?P<action>check-now|preview)")
def messages_action(req, body):
    if req.params["action"] == "preview":
        req.app.runner.command("reply_preview", 3)
    else:
        req.app.runner.command("reply_check_now")


@route("GET", "/api/logs")
def logs(req, body):
    return {"lines": list(req.app.ring.lines)[-400:] if req.app.ring else []}


# ---------------------------------------------------------------- settings & profile
def _num(v, lo, hi, name, cast=int):
    try:
        x = cast(v)
    except (TypeError, ValueError):
        raise ApiError(400, f"{name} must be a number.")
    if not lo <= x <= hi:
        raise ApiError(400, f"{name} must be between {lo} and {hi}.")
    return x


def _strings(v, pattern=None, name="value"):
    out = []
    for x in (v if isinstance(v, list) else str(v or "").split(",")):
        x = str(x).strip()
        if not x:
            continue
        if pattern and not re.fullmatch(pattern, x):
            raise ApiError(400, f"“{x}” isn't a valid {name}.")
        out.append(x)
    return out


def clean_settings(s):
    d = merge(DEFAULTS, s)
    if d["mode"] not in ("dry-run", "approve", "auto"):
        raise ApiError(400, "Mode must be dry-run, approve or auto.")
    jf = d["job_feed"]
    jf["enabled"] = bool(jf.get("enabled"))
    jf["source"] = str(jf.get("source") or "").strip()
    if jf["source"]:
        parse_source(jf["source"])
    jf["check_seconds"] = _num(jf.get("check_seconds"), 15, 3600, "Check every (seconds)")
    jf["catch_up_hours"] = _num(jf.get("catch_up_hours"), 0, 72, "Catch-up hours", float)
    jf["prescreen"] = bool(jf.get("prescreen"))
    jf["follow_link_domains"] = _strings(jf.get("follow_link_domains"), r"[a-z0-9.-]+\.[a-z]{2,}", "domain")
    d["search_enabled"] = bool(d.get("search_enabled"))
    d["search_urls"] = _strings(d.get("search_urls"), r"https://(www\.)?workana\.com/\S+", "Workana search link")
    f = d["filters"]
    f["min_score"] = _num(f.get("min_score"), 0, 100, "Minimum score")
    f["min_budget_usd"] = _num(f.get("min_budget_usd"), 0, 10 ** 6, "Minimum budget", float)
    f["max_existing_bids"] = _num(f.get("max_existing_bids"), 0, 10 ** 4, "Maximum existing bids")
    f["languages"] = [x.lower() for x in _strings(f.get("languages"), r"[A-Za-z]{2}", "language code")]
    f["exclude_keywords"] = _strings(f.get("exclude_keywords"))
    f["safety_level"] = _num(f.get("safety_level"), 0, 100, "Safety level")
    names = {"minor": "a minor red flag", "moderate": "a moderate red flag", "serious": "a serious red flag",
             "client": "each client check failed"}
    pts = {**DEFAULTS["filters"]["safety_points"], **(f.get("safety_points") or {})}
    f["safety_points"] = {k: _num(pts[k], 0, 100, f"Safety points for {names[k]}") for k in names}
    lim = d["limits"]
    for k, lo, hi in (("max_bids_per_day", 0, 500), ("max_new_projects_per_cycle", 1, 200),
                      ("min_delay_seconds", 0, 7200), ("max_delay_seconds", 0, 7200), ("poll_minutes", 1, 1440)):
        lim[k] = _num(lim.get(k), lo, hi, k.replace("_", " "))
    if lim["min_delay_seconds"] > lim["max_delay_seconds"]:
        raise ApiError(400, "The minimum pause can't be longer than the maximum pause.")
    hours = lim.get("active_hours") or [0, 24]
    lim["active_hours"] = [_num(hours[0], 0, 23, "Start hour"), _num(hours[1], 1, 24, "End hour")]
    if lim["active_hours"][0] >= lim["active_hours"][1]:
        raise ApiError(400, "Active hours: the start must be before the end.")
    n = d["notify"]
    n["telegram_chat_id"] = str(n.get("telegram_chat_id") or "").strip()
    if n["telegram_chat_id"] and not re.fullmatch(r"-?\d{3,20}", n["telegram_chat_id"]):
        raise ApiError(400, "The Telegram chat id is a number.")
    n["check_workana_inbox"] = bool(n.get("check_workana_inbox"))
    e = d["email"]
    e["enabled"] = bool(e.get("enabled"))
    h = d["humanizer"]
    h["enabled"] = bool(h.get("enabled"))
    h["service"] = h.get("service") or "auto"
    if h["service"] not in ("auto", "humanizeai_pro", "custom"):
        raise ApiError(400, "Humanizer service: auto, humanizeai_pro or custom.")
    if h.get("url") and not str(h["url"]).startswith("https://"):
        raise ApiError(400, "The humanizer URL must start with https://")
    if h["enabled"] and h["service"] == "custom" and not h.get("url"):
        raise ApiError(400, "Add your humanizer's endpoint URL, or choose HumanizeAI.pro.")
    h["wait_seconds"] = _num(h.get("wait_seconds", 150), 10, 600, "Humanizer wait")
    if not isinstance(h.get("extra_body"), dict):
        raise ApiError(400, "Humanizer extra fields must be a JSON object.")
    h["min_chars"] = _num(h.get("min_chars"), 0, 10000, "Humanizer minimum length")
    a = d["anthropic"]
    for role, what in (("match", "checking projects and messages"), ("write", "writing")):
        model = str(a.get(f"{role}_model") or "").strip()
        if not re.fullmatch(r"claude-[a-z0-9][a-z0-9.-]{1,80}", model):
            raise ApiError(400, f"Claude model for {what}: use a model ID such as claude-sonnet-5-5.")
        a[f"{role}_model"] = model
        a[f"{role}_effort"] = a.get(f"{role}_effort") or "off"
        if a[f"{role}_effort"] not in EFFORTS:
            raise ApiError(400, "Thinking effort: off, low, medium, high, xhigh or max.")
    pr = d["prompts"]
    for kind, default, label in (("bid", DEFAULT_BID_PROMPT, "Proposal prompt"), ("reply", DEFAULT_REPLY_PROMPT, "Reply prompt")):
        text = str(pr.get(kind) or "").replace("\r\n", "\n").strip()
        if len(text) > PROMPT_MAX:
            raise ApiError(400, f"{label}: up to {PROMPT_MAX:,} characters (now {len(text):,}).")
        pr[kind] = "" if same_text(text, default) else text
    ws = d["writing_style"]
    for key, allowed, label in (("tone", TONES, "Tone"), ("level", LEVELS, "Writing level"), ("length", LENGTHS, "Length")):
        ws[key] = ws.get(key) or next(iter(allowed))
        if ws[key] not in allowed:
            raise ApiError(400, f"{label}: one of {', '.join(allowed)}.")
    ws["custom"] = bool(ws.get("custom"))
    ws["samples"] = str(ws.get("samples") or "").strip()
    n = words(ws["samples"])
    if n > MAX_WORDS:
        raise ApiError(400, f"Your writing for Custom style: up to {MAX_WORDS:,} words (now {n:,}).")
    if ws["custom"] and n < MIN_WORDS:
        raise ApiError(400, f"Custom style needs at least {MIN_WORDS} words of your own writing (now {n}).")
    ar = d["auto_reply"]
    if ar.get("mode") not in ("off", "approve", "auto"):
        raise ApiError(400, "Reply mode must be off, approve or auto.")
    ar.pop("same_language_for", None)
    ar.pop("default_language", None)
    mine = []
    for x in _strings(ar.get("my_languages"), r"[A-Za-z]{2}", "language code"):
        if x.lower() not in mine:
            mine.append(x.lower())
    if not mine:
        raise ApiError(400, "Choose at least one of your languages.")
    ar["my_languages"] = mine
    if ar.get("reply_language") not in ("match", "fixed"):
        raise ApiError(400, "Reply language must be match or fixed.")
    ar["main_language"] = str(ar.get("main_language") or mine[0]).lower()
    if ar["main_language"] not in mine:
        raise ApiError(400, "Your main reply language must be one of your languages.")
    if ar.get("client_requests") not in ("mine", "any"):
        raise ApiError(400, "Client language requests must be mine or any.")
    ar["humanize"] = bool(ar.get("humanize"))
    ar["check_minutes"] = _num(ar.get("check_minutes"), 1, 240, "Check messages every (minutes)", float)
    dm = ar.get("delay_minutes") or [2, 8]
    ar["delay_minutes"] = [_num(dm[0], 0, 240, "Wait before replying, from", float), _num(dm[1], 0, 240, "Wait before replying, to", float)]
    if ar["delay_minutes"][0] > ar["delay_minutes"][1]:
        raise ApiError(400, "The shortest wait before replying can't be longer than the longest.")
    ar["max_per_conversation_per_day"] = _num(ar.get("max_per_conversation_per_day"), 0, 50, "Replies per conversation per day")
    ar["my_name"] = str(ar.get("my_name") or "").strip()[:80]
    pat = str(ar.get("conversation_link_pattern") or "").strip()
    try:
        re.compile(pat)
    except re.error:
        raise ApiError(400, "The conversation link pattern isn't a valid regular expression.")
    ar["conversation_link_pattern"] = pat[:300] or DEFAULTS["auto_reply"]["conversation_link_pattern"]
    ar["send_with_enter"] = bool(ar.get("send_with_enter"))
    ar["type_like_person"] = bool(ar.get("type_like_person", True))
    ar["typing_wpm"] = _num(ar.get("typing_wpm", 70), 10, 400, "Typing speed")
    cc = d["client_check"]
    cc["enabled"] = bool(cc.get("enabled"))
    cc["min_rating"] = _num(cc.get("min_rating"), 0, 5, "Minimum client rating", float)
    cc["require_payment_verified"] = bool(cc.get("require_payment_verified"))
    cc["skip_new_clients"] = bool(cc.get("skip_new_clients"))
    cc["min_hire_rate"] = _num(cc.get("min_hire_rate"), 0, 100, "Minimum hire rate", float)
    qc = d["quality_check"]
    qc["enabled"] = bool(qc.get("enabled"))
    qc["min_score"] = _num(qc.get("min_score"), 0, 100, "Minimum quality")
    dc = d["duplicate_check"]
    dc["enabled"] = bool(dc.get("enabled"))
    dc["threshold"] = _num(dc.get("threshold"), 0.2, 1, "Similarity limit", float)
    dc["days"] = _num(dc.get("days"), 1, 365, "Compare with the last (days)")
    pr = d["pricing"]
    pr["hourly_rate_usd"] = _num(pr.get("hourly_rate_usd"), 0, 10000, "Hourly rate", float)
    pr["min_project_usd"] = _num(pr.get("min_project_usd"), 0, 10 ** 6, "Minimum project price", float)
    if pr.get("strategy") not in STRATEGIES:
        raise ApiError(400, "Pricing strategy must be auto, competitive, balanced or premium.")
    d["portfolio"]["include_links"] = bool(d["portfolio"].get("include_links"))
    d["learning"]["use_examples"] = bool(d["learning"].get("use_examples"))
    bb = d["bid_budget"]
    bb["enabled"] = bool(bb.get("enabled"))
    bb["monthly_bids"] = _num(bb.get("monthly_bids"), 0, 100000, "Bids per month")
    bb["renews_on_day"] = _num(bb.get("renews_on_day"), 1, 31, "Renewal day")
    bb["reserve_percent"] = _num(bb.get("reserve_percent"), 0, 90, "Reserve")
    bb["reserve_min_score"] = _num(bb.get("reserve_min_score"), 0, 100, "Score needed from the reserve")
    bb["platforms"] = [x for x in _strings(bb.get("platforms")) if x in ("workana", "freelancer", "freelas99")] or ["workana"]
    dg = d["digest"]
    dg["enabled"] = bool(dg.get("enabled"))
    if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", str(dg.get("time") or "")):
        raise ApiError(400, "The summary time must look like 08:30.")
    fu = d["follow_ups"]
    if fu.get("mode") not in ("off", "approve", "auto"):
        raise ApiError(400, "Follow-ups must be off, approve or auto.")
    fu["after_days"] = _num(fu.get("after_days"), 1, 30, "Follow up after (days)")
    wn = d["wins"]
    wn["default_delivery_days"] = _num(wn.get("default_delivery_days"), 1, 365, "Default delivery time")
    wn["remind_days_before"] = sorted({_num(x, 0, 60, "Reminder days") for x in _strings(wn.get("remind_days_before"))},
                                      reverse=True)
    sf = d["safety"]
    sf["auto_pause"] = bool(sf.get("auto_pause"))
    sf["max_errors_in_row"] = _num(sf.get("max_errors_in_row"), 0, 100, "Errors in a row before pausing")
    sf["no_reply_alert_after"] = _num(sf.get("no_reply_alert_after"), 0, 1000, "Proposals without answers")
    sf["pause_on_no_replies"] = bool(sf.get("pause_on_no_replies"))
    pl = d["platforms"]
    pl["workana"]["enabled"] = bool(pl["workana"].get("enabled"))
    fl = pl["freelancer"]
    fl["enabled"] = bool(fl.get("enabled"))
    fl["query"] = str(fl.get("query") or "").strip()[:200]
    fl["jobs"] = [int(x) for x in _strings(fl.get("jobs"), r"\d{1,7}", "skill id")]
    fl["project_types"] = [x for x in _strings(fl.get("project_types")) if x in ("fixed", "hourly")] or ["fixed", "hourly"]
    fl["min_avg_price"] = _num(fl.get("min_avg_price"), 0, 10 ** 6, "Minimum average price", float)
    fl["check_minutes"] = _num(fl.get("check_minutes"), 5, 1440, "Check Freelancer.com every (minutes)")
    fl["max_per_check"] = _num(fl.get("max_per_check"), 1, 50, "Projects per check")
    fl["milestone_percentage"] = _num(fl.get("milestone_percentage"), 1, 100, "Milestone percentage")
    if not re.fullmatch(r"https://[a-z0-9.-]+(:\d+)?(/\S*)?|http://(127\.0\.0\.1|localhost)(:\d+)?(/\S*)?",
                        str(fl.get("api_base") or "")):
        raise ApiError(400, "The Freelancer.com API address must start with https://")
    nf = pl["freelas99"]
    nf["enabled"] = bool(nf.get("enabled"))
    nf["search_urls"] = _strings(nf.get("search_urls"), r"https://(www\.)?99freelas\.com\.br/\S+", "99Freelas search link")
    nf["check_minutes"] = _num(nf.get("check_minutes"), 5, 1440, "Check 99Freelas every (minutes)")
    cx = d["connects"]
    cx["enabled"] = bool(cx.get("enabled"))
    cx["read_from_workana"] = bool(cx.get("read_from_workana"))
    cx["read_every_hours"] = _num(cx.get("read_every_hours"), 1, 168, "Read connects every (hours)", float)
    cx["pages"] = _strings(cx.get("pages"), r"https://(www\.)?workana\.com/\S*", "Workana page address")
    cx["leftover_hours"] = _num(cx.get("leftover_hours"), 6, 96, "Hours before Monday for leftovers")
    cx["leftover_min_score"] = _num(cx.get("leftover_min_score"), 0, 100, "Score for leftover weekly connects")
    cx["max_bids_low_match"] = _num(cx.get("max_bids_low_match"), 0, 1000, "Bids limit for weaker matches")
    cx["extra_min_score"] = _num(cx.get("extra_min_score"), 0, 100, "Score for extra connects")
    cx["extra_per_week"] = _num(cx.get("extra_per_week"), 0, 1000, "Extra connects per week")
    cx["extra_keep"] = _num(cx.get("extra_keep"), 0, 10000, "Extra connects to keep")
    if cx["leftover_min_score"] > d["filters"]["min_score"]:
        raise ApiError(400, "The score for leftover weekly connects should be at most your minimum match score.")
    if cx["extra_min_score"] < d["filters"]["min_score"]:
        raise ApiError(400, "The score for extra connects should be at least your minimum match score.")
    ap = d["autopilot"]
    ap["enabled"] = bool(ap.get("enabled"))
    ap["floor_score"] = _num(ap.get("floor_score"), 0, 100, "Never bid below")
    ap["every_hours"] = _num(ap.get("every_hours"), 6, 168, "Plan every (hours)", float)
    sc = d["scam"]
    if d["filters"].get("on_fail") not in ("hold", "skip"):
        raise ApiError(400, "Matches a check flags: hold (write the proposal and hold it) or skip.")
    if sc.get("likely") not in ("skip", "hold"):
        raise ApiError(400, "Likely scams: skip or hold.")
    if sc.get("possible") not in ("hold", "skip", "allow"):
        raise ApiError(400, "Possible scams: hold, skip or allow.")
    sc["alert"] = bool(sc.get("alert"))
    d["browser"]["headless"] = bool(d["browser"].get("headless"))
    if d["browser"].get("channel") not in ("", None, "chrome", "msedge"):
        raise ApiError(400, "Browser must be the built-in one, chrome or msedge.")
    if d["browser"].get("where") not in ("yours", "own"):
        raise ApiError(400, "Where BidPilot opens Workana: your browser (yours) or its own window (own).")
    d["ui"]["port"] = _num(d["ui"].get("port"), 1024, 65535, "Port")
    return d


@route("GET", "/api/settings")
def get_settings(req, body):
    return {"settings": load_raw(req.app.cfg_path),
            "prompt_defaults": {"bid": DEFAULT_BID_PROMPT, "reply": DEFAULT_REPLY_PROMPT}}


# "See the full prompt" in Settings, Prompts: what Claude reads, with a sample project and conversation
SAMPLE_PROJECT = """Chatbot for our dental clinic's website
Budget: USD 500 - 1,000 (fixed price) · 7 proposals · published 2 hours ago

We are a dental clinic in Lisbon. We need a chatbot on our website that answers patients' questions from our FAQ and
price list, and lets them ask for an appointment (we confirm it by phone). It must work in Portuguese and English.

Please start your proposal with the word "molar", tell us about a similar project you did, and how long the first
version would take.

Client: Clínica Sorriso · Portugal · 4.8 stars (12 reviews) · 9 projects posted"""
SAMPLE_FORM = {"context": "Send your proposal for: Chatbot for our dental clinic's website", "fields": [
    {"idx": 0, "kind": "textarea", "label": "Proposal", "required": True},
    {"idx": 1, "kind": "number", "label": "Amount (USD)", "required": True},
    {"idx": 2, "kind": "number", "label": "Delivery time (days)", "required": True},
    {"idx": 3, "kind": "button", "label": "Send proposal"}]}
SAMPLE_PROPOSAL = ("molar: you need a website chatbot that answers patients from your FAQ and price list and takes "
                   "appointment requests, in Portuguese and English. … (the proposal you sent)")
SAMPLE_THREAD = ("Clínica Sorriso: Hi! Thanks for your proposal. Could you start on Monday? And could the chatbot also "
                 "email us when a patient asks for an appointment?")


@route("POST", "/api/prompts/preview")
def prompts_preview(req, body):
    kind = body.get("kind")
    if kind not in ("bid", "reply"):
        raise ApiError(400, "Which prompt: bid or reply.")
    text = str(body.get("text") or "").replace("\r\n", "\n").strip()
    if len(text) > PROMPT_MAX:
        raise ApiError(400, f"Up to {PROMPT_MAX:,} characters (now {len(text):,}).")
    raw = merge(load_raw(req.app.cfg_path), body.get("settings") or {})     # with your unsaved changes
    cfg = SimpleNamespace(prompts={kind: text}, writing_style=raw.get("writing_style") or {})
    p = data_file(raw.get("profile_file", "profile.md"))
    profile = (p.read_text(encoding="utf-8") if p.exists() else "").strip() or "(Your profile is empty: add it on the Profile page.)"
    if kind == "bid":
        message, tool = draft_prompt(cfg, SAMPLE_PROJECT, SAMPLE_FORM), FILL_TOOL["name"]
    else:
        ar = raw.get("auto_reply") or {}
        message = reply_prompt(cfg, SAMPLE_THREAD, SAMPLE_PROPOSAL, ar.get("my_name", ""), LLM.language_rule(ar))
        tool = REPLY_TOOL["name"]
    return {"system": system_text(profile), "message": message, "tool": tool, "prompt": prompt_text(cfg, kind)}


HUMANIZER_SAMPLE = ("Hi! I read your project and I can build the assistant you described. I have built similar chatbots "
                    "that answer customers from a company's own documents, with tests and a short guide for your team. "
                    "I would start with a small working version in the first week, so you can try it with real "
                    "questions, and then improve the answers together. Which documents should it answer from first?")


@route("POST", "/api/humanizer/test")
def humanizer_test(req, body):
    """Settings, Humanizer, Test: one sample paragraph through your humanizer (it uses one request of its credits)."""
    from .humanizer import Humanizer
    cfg = dict(load_raw(req.app.cfg_path).get("humanizer") or {})
    cfg["enabled"] = True
    hz = Humanizer(cfg, (req.app.vault.secrets.get("humanizer_api_key") or "") if req.app.vault else "")
    ok, out, secs = hz.test(HUMANIZER_SAMPLE)
    return {"ok": ok, "service": hz.name, "seconds": secs, "before": HUMANIZER_SAMPLE,
            ("text" if ok else "error"): out}


@route("POST", "/api/humanizer/use")
def humanizer_use(req, body):
    """Turn the humanizer on (after you add its key in Settings): proposals and replies are reworded from now on."""
    app = req.app
    raw = load_raw(app.cfg_path)
    raw["humanizer"]["enabled"] = bool(body.get("on", True))
    Config.save(app.cfg_path, clean_settings(raw))
    app.settings_changed()
    return {"ok": True}


@route("POST", "/api/settings")
def save_settings(req, body):
    app = req.app
    path = resolve_path(app.cfg_path)
    new = clean_settings(merge(load_raw(app.cfg_path), body.get("settings") or {}))
    backup = path.read_text(encoding="utf-8") if path.exists() else None
    Config.save(app.cfg_path, new)
    try:
        Config(app.cfg_path)
    except SystemExit as e:
        if backup is not None:
            path.write_text(backup, encoding="utf-8")
        raise ApiError(400, str(e))
    app.settings_changed()
    return {"ok": True, "settings": new}


@route("GET", "/api/profile")
def get_profile(req, body):
    p = data_file(load_raw(req.app.cfg_path).get("profile_file", "profile.md"))
    return {"text": p.read_text(encoding="utf-8") if p.exists() else ""}


def _write_profile(app, text):
    """Saves your profile; the previous one is kept as profile.md.bak."""
    if len(text) > 60000:
        raise ApiError(400, "The profile is too long (60,000 characters max).")
    p = data_file(load_raw(app.cfg_path).get("profile_file", "profile.md"))
    if p.exists():
        shutil.copyfile(p, p.with_suffix(".md.bak"))
    p.write_text(text, encoding="utf-8")
    app.settings_changed(feed_too=False)


@route("POST", "/api/profile")
def save_profile(req, body):
    _write_profile(req.app, str(body.get("text") or ""))
    return {"ok": True}


def _kv_json(store, key):
    try:
        return json.loads(store.kv_get(key) or "null")
    except ValueError:
        return None


@route("GET", "/api/profile/import")
def profile_import_state(req, body):
    """Where reading your Workana profile stands, and the suggestion waiting for your review."""
    st = req.app.store
    # the status first: the suggestion is saved before "done", so a "done" read here always comes with its suggestion
    status = _kv_json(st, "profile_import") or {"state": "none"}
    sug = _kv_json(st, "profile_suggestion")
    if sug:
        have = st.portfolio()
        titles = {(p.get("title") or "").strip().lower() for p in have}
        links = {(p.get("link") or "").strip().lower() for p in have if p.get("link")}
        for it in sug.get("portfolio") or []:
            it["exists"] = it["title"].lower() in titles or bool(it.get("link") and it["link"].lower() in links)
    return {"status": status, "suggestion": sug}


@route("POST", "/api/profile/import")
def profile_import_start(req, body):
    url = str(body.get("url") or "").strip()
    if url and not re.fullmatch(r"https://(www\.)?workana\.com/\S+", url, re.I):
        raise ApiError(400, "Paste the address of your profile on Workana. It starts with https://www.workana.com/")
    r = req.app.runner
    if not r or not r.bot:
        raise ApiError(400, (r.error if r and r.error else "") or "BidPilot isn't ready yet. Try again in a moment.")
    if not r.cfg.api_key:
        raise ApiError(400, "Add your Anthropic API key in Keys & security first: Claude writes the profile.")
    req.app.store.kv_set("profile_import", json.dumps({"state": "working"}))
    r.command("profile_import", url)
    return {"ok": True}


def _import_working(app):
    app.store.kv_set("profile_import", json.dumps({"state": "working"}))


def _start_suggestion(app, fn):
    """Claude writes the suggestion in the background (no browser needed); the page follows /api/profile/import."""
    _import_working(app)

    def work():
        try:
            fn()
            app.store.kv_set("profile_import", json.dumps({"state": "done"}))
        except Exception as e:
            log.warning("Profile suggestion failed: %s", e)
            app.store.kv_set("profile_import", json.dumps({"state": "error", "error": str(e)[:300] or type(e).__name__}))
    threading.Thread(target=work, name="profile-suggestion", daemon=True).start()


def _ready_bot(app, claude=True):
    r = app.runner
    if not r or not r.bot:
        raise ApiError(400, (r.error if r and r.error else "") or "BidPilot isn't ready yet. Try again in a moment.")
    if claude and not r.cfg.api_key:
        raise ApiError(400, "Add your Anthropic API key in Keys & security first: Claude writes the profile.")
    return r.bot


@route("POST", "/api/profile/resume")
def profile_resume(req, body):
    """A resume (PDF, Word or text) for Claude to turn into a suggested profile and portfolio."""
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", str(body.get("name") or "resume").split("/")[-1].split("\\")[-1])[:120]
    try:
        data = base64.b64decode(str(body.get("data") or ""), validate=True)
    except ValueError:
        raise ApiError(400, "The file didn't arrive in one piece. Try again.")
    try:
        doc = resume.read(name, data)
    except resume.ResumeError as e:
        raise ApiError(400, str(e))
    bot = _ready_bot(req.app)
    _start_suggestion(req.app, lambda: bot.suggest_from_resume(name, doc))
    return {"ok": True}


# ---------------------------------------------------------------- BidPilot Connector (the extension in your browser)
CONNECTOR_TTL = 15 * 60
WORKANA_PAGE = re.compile(r"https://([a-z0-9-]+\.)?workana\.com/\S*", re.I)


def _connector_take(app, code, actions, first=None):
    """The one-time request this answers: it must be BidPilot's own, unused and recent. first() runs before the page
    can see it as received (so a page that sees "received" never reads the state from before)."""
    with app.lock:
        r = app.connector.get(str(code or ""))
        if not r or r["action"] not in actions:
            raise ApiError(403, "This tab wasn't opened by BidPilot. Start again from BidPilot.")
        if r["state"] != "waiting":
            raise ApiError(403, "This was already sent. Start again from BidPilot if you need to.")
        if time.time() - r["at"] > CONNECTOR_TTL:
            r["state"] = "expired"
            raise ApiError(403, "This request expired. Start again from BidPilot.")
        if first:
            first()
        r["state"] = "received"
        return r


def _workana_cookies(raw):
    """Your browser's Workana cookies, as BidPilot's browser takes them. Cloudflare's own stay out: they only work
    in the browser that got them."""
    out, now = [], time.time()
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict):
            continue
        name, value, domain = str(c.get("name") or ""), str(c.get("value") or ""), str(c.get("domain") or "")
        if (not name or len(name) > 256 or len(value) > 8192 or CLOUDFLARE_COOKIE.match(name)
                or not re.fullmatch(r"\.?([a-z0-9-]+\.)*workana\.com", domain, re.I)):
            continue
        exp = c.get("expirationDate")
        if isinstance(exp, (int, float)) and not c.get("session") and exp <= now:
            continue
        same = {"no_restriction": "None", "lax": "Lax", "strict": "Strict"}.get(str(c.get("sameSite") or "").lower(), "Lax")
        secure = bool(c.get("secure"))
        if same == "None" and not secure:
            same = "Lax"
        out.append({"name": name, "value": value, "domain": domain, "path": str(c.get("path") or "/")[:512],
                    "expires": float(exp) if isinstance(exp, (int, float)) and not c.get("session") else -1,
                    "httpOnly": bool(c.get("httpOnly")), "secure": secure, "sameSite": same})
    return out[:150]


@route("POST", "/api/connector/request")
def connector_request(req, body):
    """BidPilot asks the connector in this browser for your Workana profile or login. You get the Workana address
    to open, with a one-time code in it."""
    action = str(body.get("action") or "")
    if action not in ("profile", "login", "pair"):
        raise ApiError(400, "Unknown request.")
    port = str(body.get("port") or req.app.port)
    if action == "pair":         # Settings → Connect this browser: the page hands the code to the connector itself
        code = secrets.token_urlsafe(24)
        with req.app.lock:
            req.app.connector[code] = {"action": "pair", "at": time.time(), "state": "waiting"}
        return {"code": code}
    if f"127.0.0.1:{port}" not in req.app.allowed_hosts:
        port = str(req.app.port)
    if action == "profile":
        _ready_bot(req.app)
        url = str(body.get("url") or "").strip() or (req.app.store.kv_get("workana_profile_url") or "")
        if url and not re.fullmatch(r"https://(www\.)?workana\.com/\S+", url, re.I):
            raise ApiError(400, "Paste the address of your profile on Workana. It starts with https://www.workana.com/")
        what, target = ("profile", url) if url else ("find", "https://www.workana.com/dashboard")
    else:
        _ready_bot(req.app, claude=False)
        what, target = "login", "https://www.workana.com/dashboard"
    code = secrets.token_urlsafe(24)
    with req.app.lock:
        now = time.time()
        for k in [k for k, v in req.app.connector.items() if now - v["at"] > 2 * CONNECTOR_TTL]:
            del req.app.connector[k]
        req.app.connector[code] = {"action": what, "at": now, "state": "waiting"}
    return {"code": code, "open": f"{target.split('#')[0]}#bidpilot={what}.{code}.{port}"}


@route("GET", r"/api/connector/request/(?P<code>[A-Za-z0-9_-]{16,64})")
def connector_request_state(req, body):
    code = req.params["code"]
    with req.app.lock:
        r = dict(req.app.connector.get(code) or {})
    if not r:
        return {"state": "unknown"}
    if r["state"] == "waiting" and time.time() - r["at"] > CONNECTOR_TTL:
        r["state"] = "expired"
    out = {"state": r["state"]}
    if r["action"] == "login":
        out["login"] = req.app.runner.login_checks.get(code) if req.app.runner else None
    return out


# ---------------------------------------------------------------- your browser, through BidPilot Connector
def _token_hash(token):
    return hashlib.sha256(str(token).encode()).hexdigest()


@route("POST", "/api/connector/pair", auth="connector")
def connector_pair(req, body):
    """The connector trades the one-time code from Settings for a key of its own. BidPilot keeps only the key's
    hash, and connecting another browser replaces it (one browser works for BidPilot at a time)."""
    _connector_take(req.app, body.get("code"), ("pair",))
    token = secrets.token_urlsafe(32)
    req.app.store.kv_set("connector_token", _token_hash(token))
    req.app.store.kv_set("connector_paired_at", str(int(time.time())))
    BRIDGE.paired = True
    if req.app.runner:
        req.app.runner.command("probe_login")       # is Workana logged in, in this browser?
    log.info("A browser was connected to BidPilot (BidPilot Connector).")
    return {"token": token}


@route("POST", "/api/connector/poll", auth="connector")
def connector_poll(req, body):
    """The connector checks in: answers to earlier steps come in, the next steps go out. With nothing to do it
    waits up to 20 seconds before answering."""
    want = req.app.store.kv_get("connector_token") or ""
    if not want or not hmac.compare_digest(want, _token_hash(body.get("token") or "")):
        raise ApiError(401, "This browser isn't connected to BidPilot. Connect it again in Settings.", code="unpaired")
    results = body.get("results") if isinstance(body.get("results"), list) else []
    cmds = BRIDGE.poll(results[:50], str(body.get("version") or ""))
    req.unsent = lambda: BRIDGE.give_back(cmds)     # the browser closed meanwhile: they wait for its return
    return {"cmds": cmds}


@route("GET", "/api/connector/status")
def connector_status(req, body):
    paired = bool(req.app.store.kv_get("connector_token"))
    st = BRIDGE.status()
    return {"paired": paired, "connected": paired and st["connected"], "version": st["version"] if paired else ""}


@route("POST", "/api/connector/unpair")
def connector_unpair(req, body):
    req.app.store.kv_set("connector_token", "")
    BRIDGE.paired = False
    return {"ok": True}


@route("POST", "/api/connector/send/profile", auth="connector")
def connector_profile(req, body):
    page = body.get("page") if isinstance(body.get("page"), dict) else {}
    url = str(page.get("url") or "")
    if not WORKANA_PAGE.fullmatch(url):
        raise ApiError(400, "That isn't a Workana page.")
    text = str(page.get("text") or "")[:60000]
    if len(text.strip()) < 50:
        raise ApiError(400, "The page looks empty. Wait until your profile has loaded, then reload the tab.")
    links = [u[:400] for u in (page.get("links") or []) if isinstance(u, str) and re.fullmatch(r"https?://\S+", u)][:60]
    bot = _ready_bot(req.app)
    _connector_take(req.app, body.get("code"), ("find", "profile"), first=lambda: _import_working(req.app))
    _start_suggestion(req.app, lambda: bot.suggest_from_workana_page(url.split("#")[0], text, links))
    return {"ok": True}


@route("POST", "/api/connector/send/login", auth="connector")
def connector_login(req, body):
    cookies = _workana_cookies(body.get("cookies"))
    if not cookies:
        raise ApiError(400, "This browser has no Workana login. Log in to Workana in this tab, then send it again.")
    r = req.app.runner
    _ready_bot(req.app, claude=False)
    code = str(body.get("code") or "")
    _connector_take(req.app, code, ("login",))
    r.command("login_check", code, cookies)     # BidPilot saves it and tries it, between jobs
    return {"ok": True}


@route("POST", "/api/profile/import/apply")
def profile_import_apply(req, body):
    """Saves the reviewed profile, and adds the portfolio items you ticked (ones you already have are skipped)."""
    st = req.app.store
    sug = _kv_json(st, "profile_suggestion")
    if not sug:
        raise ApiError(400, "There's no suggestion to save. Read your Workana profile again.")
    text = str(body.get("text") or "")
    if len(text.strip()) < 50:
        raise ApiError(400, "The profile is empty.")
    picked = body.get("portfolio") or []
    if not isinstance(picked, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in picked):
        raise ApiError(400, "Bad portfolio selection.")
    items = sug.get("portfolio") or []
    _write_profile(req.app, text)
    have = st.portfolio()
    titles = {(p.get("title") or "").strip().lower() for p in have}
    added = 0
    for i in sorted(set(picked)):
        if not 0 <= i < len(items):
            continue
        it = items[i]
        if it["title"].lower() in titles:
            continue
        st.portfolio_save(None, it["title"], it["description"], it.get("link") or "", it.get("tags") or "")
        titles.add(it["title"].lower())
        added += 1
    st.kv_set("profile_suggestion", "")
    st.kv_set("profile_import", "")
    return {"ok": True, "added": added}


@route("POST", "/api/profile/import/discard")
def profile_import_discard(req, body):
    req.app.store.kv_set("profile_suggestion", "")
    req.app.store.kv_set("profile_import", "")
    return {"ok": True}


# ---------------------------------------------------------------- Telegram job feed
@route("POST", "/api/feed/source")
def feed_source(req, body):
    data = load_raw(req.app.cfg_path)
    if "source" in body:
        src = str(body.get("source") or "").strip()
        if src:
            parse_source(src)
        data["job_feed"]["source"] = src
    if "enabled" in body:
        data["job_feed"]["enabled"] = bool(body["enabled"])
    Config.save(req.app.cfg_path, clean_settings(data))
    req.app.settings_changed()
    return {"ok": True}


@route("POST", "/api/feed/test")
def feed_test(req, body):
    cfg = load_raw(req.app.cfg_path)["job_feed"]
    src = str(body.get("source") or cfg.get("source") or "").strip()
    if not src:
        raise ApiError(400, "Enter the Telegram link of the job channel first.")
    return req.app.feed.test(src, cfg.get("follow_link_domains") or [])


@route("POST", "/api/telegram/creds", auth="elevated")
def telegram_creds(req, body):
    api_id, api_hash = str(body.get("api_id") or "").strip(), str(body.get("api_hash") or "").strip()
    if not api_id.isdigit() or not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        raise ApiError(400, "The API ID is a number and the API hash is 32 letters/digits (from my.telegram.org).")
    req.app.vault.set_secret("telegram_api_id", api_id)
    req.app.vault.set_secret("telegram_api_hash", api_hash)
    return {"ok": True}


@route("POST", r"/api/telegram/login/(?P<step>start|code|password)", auth="elevated")
def telegram_login(req, body):
    feed = req.app.feed
    step = req.params["step"]
    if step == "start":
        return {"next": feed.login_start(body.get("phone"))}
    if step == "code":
        return {"next": feed.login_code(body.get("code"))}
    return {"next": feed.login_password(body.get("password") or "")}


@route("POST", "/api/telegram/logout", auth="elevated")
def telegram_logout(req, body):
    req.app.feed.logout()


# ---------------------------------------------------------------- keys & security
def _mask(v):
    return security.mask(v)


@route("GET", "/api/keys")
def keys(req, body):
    s = req.app.vault.secrets
    names = list(KNOWN_KEYS) + [n for n in s if n not in KNOWN_KEYS]
    return {"keys": [{"name": n, "label": KNOWN_KEYS.get(n, n), "set": bool(s.get(n)), "masked": _mask(s.get(n, "")),
                      "known": n in KNOWN_KEYS} for n in names]}


@route("POST", "/api/keys/reveal", auth="elevated")
def key_reveal(req, body):
    v = req.app.vault.secrets.get(str(body.get("name")))
    if v is None:
        raise ApiError(404, "That key isn't set.")
    return {"value": v}


@route("POST", "/api/keys/set", auth="elevated")
def key_set(req, body):
    name = str(body.get("name") or "").strip().lower()
    value = str(body.get("value") or "").strip()
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,40}", name):
        raise ApiError(400, "Key names use lowercase letters, digits and _.")
    if not value:
        raise ApiError(400, "Enter a value.")
    check = security.CHECKS.get(name)
    if check and not check[0](value) and not body.get("force"):
        raise ApiError(400, check[1] + ". Save anyway?", confirm=True)
    req.app.vault.set_secret(name, value)
    req.app.settings_changed(feed_too=name.startswith("telegram_api"))
    return {"ok": True}


@route("POST", "/api/keys/delete", auth="elevated")
def key_delete(req, body):
    req.app.vault.delete_secret(str(body.get("name")))
    req.app.settings_changed(feed_too=False)


@route("GET", "/api/security")
def security_info(req, body):
    v = req.app.vault
    mine = v.this_device_id()
    return {"devices": [{"id": d["id"], "name": d["name"], "added": d["added"], "last_used": d["last_used"],
                         "this": d["id"] == mine} for d in v.data["trusted_devices"]],
            "this_trusted": v.is_trusted_device(),
            "require_2fa_every_start": bool(v.data["settings"].get("require_2fa_every_start")),
            "recovery_left": len(v.data["recovery_hashes"]),
            "telegram_logged_in": bool(v.get_private("telegram_session")),
            "telegram_creds": bool(v.secrets.get("telegram_api_id") and v.secrets.get("telegram_api_hash")),
            "workana_session_saved": bool((v.load_session() or {}).get("cookies"))}


@route("POST", "/api/security/password", auth="elevated")
def change_password(req, body):
    app = req.app
    app.check_rate()
    try:
        check = Vault.unlock(body.get("current") or "")
    except WrongPassword:
        app.failed()
        raise ApiError(401, "The current password is wrong.")
    if not check.same_key(app.vault):
        raise ApiError(401, "The current password is wrong.")
    problem = security.password_problem(body.get("new") or "")
    if problem:
        raise ApiError(400, problem)
    app.vault.change_password(body["new"])
    return {"ok": True}


@route("POST", "/api/security/2fa/begin", auth="elevated")
def twofa_begin(req, body):
    secret = pyotp.random_base32()
    req.app.pending_totp = {"secret": secret, "for": req.token}
    return {"qr": qr_data_uri(secret), "key": spaced(secret)}


@route("POST", "/api/security/2fa/finish", auth="elevated")
def twofa_finish(req, body):
    p = req.app.pending_totp
    if not p or p["for"] != req.token:
        raise ApiError(400, "Start again.")
    if not pyotp.TOTP(p["secret"]).verify(re.sub(r"\D", "", body.get("code") or ""), valid_window=1):
        raise ApiError(400, "That code doesn't match the new authenticator. Use the newest code.")
    req.app.vault.set_totp(p["secret"])
    req.app.pending_totp = None
    return {"ok": True}


@route("POST", "/api/security/recovery", auth="elevated")
def recovery(req, body):
    codes = new_recovery_codes()
    req.app.vault.set_recovery_codes(codes)
    return {"recovery_codes": codes}


@route("POST", "/api/security/devices/remove", auth="elevated")
def device_remove(req, body):
    req.app.vault.remove_device(str(body.get("id")))


@route("POST", "/api/security/trust", auth="elevated")
def device_trust(req, body):
    req.app.vault.trust_this_device()


@route("POST", "/api/security/setting", auth="elevated")
def security_setting(req, body):
    req.app.vault.set_setting("require_2fa_every_start", bool(body.get("require_2fa_every_start")))


# ---------------------------------------------------------------- start
def serve(cfg_path="config.yaml", port=None, ring=None, open_browser=True):
    path = resolve_path(cfg_path)
    if not path.exists():
        shutil.copyfile(ROOT / "config.example.yaml", path)
        print(f"Created {path.name} from config.example.yaml")
    port = port or int(load_raw(cfg_path)["ui"].get("port", 8787))
    app = App(cfg_path, port, ring)
    # Docker sets BIDPILOT_HOST=0.0.0.0 inside the container; docker-compose publishes it on 127.0.0.1 only.
    host = os.environ.get("BIDPILOT_HOST", "127.0.0.1")
    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError:
        raise SystemExit(f"Port {port} is in use. Close the other program or use: python -m bot ui --port 8788")
    server.daemon_threads = True
    server.app = app
    app.server = server
    url = f"http://127.0.0.1:{port}"
    print(f"\n  BidPilot is running at {url}\n  (only this computer can open it). Press Ctrl+C to stop.\n")
    if open_browser and not IN_DOCKER:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        app.shutdown()
        server.server_close()

