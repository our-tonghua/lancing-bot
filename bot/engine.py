"""The bot's brain (Bot) and the background worker that drives it (Runner).

Runner owns the browser (Playwright must stay on one thread) and processes, one at a time:
  * commands from the web interface or Telegram (start, stop, approve, Workana login...)
  * jobs from the Telegram job feed, Workana searches, or links you paste in
  * a periodic check of the Workana inbox and your email
"""
import collections
import difflib
import hashlib
import json
import logging
import queue
import random
import re
import socket
import threading
import time
from datetime import datetime, timedelta, timezone

import calendar
import math
from datetime import date

from .config import DEFAULTS, IN_DOCKER, Config
from .freelancer import FreelancerAPI, FreelancerError, awarded, bid_form, normalize, page_text, read_bid
from .freelancer import usd as fl_usd
from .humanizer import Humanizer
from .llm import LANG_NAMES, LLM, lang_name, red_flags_of
from .mailwatch import MailWatch
from .notify import Telegram
from .pricing import learned_position, most_similar, price_position
from .pricing import suggest as price_suggest
from . import connects as cx
from .results import compute as compute_results
from .results import winning_examples
from .safety import AttentionNeeded
from .scam import floor_risk, worst
from .scam import hints as scam_hints
from .sites import FREELAS99, NAMES, SITES, WORKANA
from .store import Store
from .workana import NotLoggedIn, WindowClosed, Workana
from . import typist
from .bridge import BRIDGE, BrowserAway, YourBrowser

log = logging.getLogger("bot")
EDITABLE = ("text", "textarea", "richtext")


class Interrupted(Exception):
    pass


TITLE_PREFIX = re.compile(r"^(?:new\s+(?:project|job)|novo\s+projeto|nuevo\s+proyecto|projeto|proyecto|project|job|"
                          r"vaga|trabajo)\s*[:\-–—]\s*", re.I)


DEFAULT_CONV_PATTERN = r"/(?:inbox|messages)/(?!bid/)[^/?#]+"


def _norm(t):
    return re.sub(r"[\W_]+", " ", (t or "").lower()).strip()


def same_message(a, b):
    """Claude copies the client's message each time it reads the thread; allow small differences."""
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    return a == b or a in b or b in a or difflib.SequenceMatcher(None, a, b).ratio() > 0.85


def _code(x):
    return (x or "").strip().lower()[:2]


def pick_language(ar, client_lang, requested, override):
    """Which language to reply in. Returns (language, note, unsupported_request, new_remembered_language).

    Order: a request in the client's latest message, then a request remembered for this conversation,
    then your settings (match the client's language if it's one of yours, or always your main language)."""
    mine = [_code(c) for c in ar.get("my_languages") or ["en"]]
    main = _code(ar.get("main_language")) or mine[0]
    any_ok = ar.get("client_requests") == "any"
    usual = main if ar.get("reply_language") == "fixed" or client_lang not in mine else client_lang
    if requested:
        if requested in mine or any_ok:
            return requested, f"The client asked for {lang_name(requested)}.", None, requested
        if override and (override in mine or any_ok):
            usual = override
        return (usual, f"The client asked for {lang_name(requested)}, which isn't one of your languages, so the "
                       f"reply is in {lang_name(usual)} and says which languages you use.", requested, None)
    if override and (override in mine or any_ok):
        return override, f"Replying in {lang_name(override)}, as the client asked earlier.", None, None
    return usual, "", None, None


INVITE = re.compile(r"\b(contact|message|call|text|reach|add|find|ping|write|talk to)\s+me\s+(on|at|via|in)\b|"
                    r"\b(fale|fala|chama|chame|me\s+chama|contate|contacte|escreva|escrib[ae]|hábla|habla)\w*\s+"
                    r"(comigo\s+)?(no|pelo|por|en|al|via)\s+(whats|telegram|skype|discord)|"
                    r"\b(whats\s?app|telegram|skype|discord)\s*[:#@]\s*\S+", re.I)


def contact_problem(text, profile="", strict=True):
    """What in a message would break the sites' rule against sharing contact details, or None.
    strict=False (proposals): messaging apps may be named as technologies ("I build Telegram bots"); only
    invitations and handles count."""
    if re.search(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", text, re.I):
        return "an email address"
    for m in re.finditer(r"\+?\d[\d\s().-]{7,}\d", text):
        if len(re.sub(r"\D", "", m.group())) >= 9:
            return "a phone number"
    if re.search(r"wa\.me|t\.me/", text, re.I) or INVITE.search(text):
        return "an invitation to talk outside the site"
    if strict and re.search(r"\b(whats\s?app|telegram|skype|discord|viber|wechat|signal app)\b", text, re.I):
        return "an outside messaging app"
    for u in re.findall(r"(?:https?://|www\.)[^\s)\]>\"']+", text):
        if u.rstrip(".,;:!?") not in (profile or ""):
            return f"a link that isn't in your profile ({u})"
    return None


def guess_title(text, slug):
    """A readable title from a Telegram post, before the real page is read."""
    for line in (text or "").splitlines():
        t = TITLE_PREFIX.sub("", re.sub(r"^\W+", "", line.strip())).strip()
        if len(t) >= 6 and not t.lower().startswith(("http", "www.")):
            t = re.split(r"(?<=[.!?])\s", t, maxsplit=1)[0].rstrip(".")
            return t if len(t) <= 90 else t[:87].rsplit(" ", 1)[0] + "…"
    return slug.replace("-", " ").capitalize()


DASHBOARD_URL = "https://www.workana.com/dashboard"
# Cloudflare's check cookies: each browser keeps its own (one browser's don't work in another)
CLOUDFLARE_COOKIE = re.compile(r"^(cf_clearance|__cf_bm|_cfuvid|__cflb|cf_chl_.*|cf_ob_info|cf_use_ob)$")


def with_browser_login(state, cookies):
    """BidPilot's saved login with Workana's own cookies taken from your browser. BidPilot keeps its own Cloudflare
    cookies and its logins on other sites."""
    state = json.loads(json.dumps(state)) if state else {"cookies": [], "origins": []}
    kept = [c for c in state.get("cookies") or []
            if not str(c.get("domain") or "").lower().endswith("workana.com") or CLOUDFLARE_COOKIE.match(str(c.get("name")))]
    state["cookies"] = kept + list(cookies)
    return state
CONTACT_LINK = re.compile(r"^(mailto|tel):|wa\.me/|whatsapp|t\.me/|telegram\.(me|dog)/|skype:|discord\.(gg|com/invite)", re.I)


def portfolio_items(items, links, limit=30):
    """Portfolio items from Claude, made safe to keep: the same limits as adding one by hand, links only if the
    page really had them (and never contact links)."""
    out, seen = [], set()
    for it in items or []:
        if not isinstance(it, dict):
            continue
        title = re.sub(r"\s+", " ", str(it.get("title") or "")).strip()[:120]
        desc = str(it.get("description") or "").strip()[:1200]
        link = str(it.get("link") or "").strip()[:400]
        # links: the ones the source really has (None: a PDF, read by Claude itself)
        if link and ((links is not None and link not in links) or not re.fullmatch(r"https?://\S+", link)
                     or CONTACT_LINK.search(link)):
            link = ""
        tags = ", ".join(t.strip() for t in str(it.get("tags") or "").split(",") if t.strip())[:300]
        if title and desc and title.lower() not in seen:
            seen.add(title.lower())
            out.append({"title": title, "description": desc, "link": link, "tags": tags})
    return out[:limit]


def dropped_lines(old, new, limit=10):
    """Lines you wrote (not placeholders) that a suggested profile no longer has, word for word."""
    have = {re.sub(r"\s+", " ", x).strip() for x in new.splitlines()}
    out = []
    for line in old.splitlines():
        t = re.sub(r"\s+", " ", line).strip()
        if len(t) > 3 and "<!--" not in t and t not in have and t not in out:
            out.append(t)
    return out[:limit]


class Bot:
    def __init__(self, cfg: Config, vault, store: Store, pw_provider=None):
        self.cfg = cfg
        self.vault = vault
        self.store = store
        self.tg = Telegram(cfg.tg_token, cfg.tg_chat_id)
        self.humanizer = Humanizer(cfg.humanizer, cfg.humanizer_key)
        self.mail = MailWatch(cfg.email, cfg.email_password, store)
        self._llm = None
        self._wk = None
        self.pw_provider = pw_provider          # returns a shared Playwright instance (Runner)
        self.interrupted = lambda: False        # Runner sets this so long waits can be stopped
        self.reply_backlog = False
        self.on_pause_change = lambda paused: None
        self.on_login_ok = lambda: None           # Workana's inbox opened: the login works
        self.on_busy = lambda label: None         # what BidPilot is doing right now, for the dashboard
        self.tg_offset = int(self.store.kv_get("tg_offset", "0"))
        self.enqueue = None          # the runner's queue (for "Write it anyway" from Telegram)
        self.paused = self.store.kv_get("paused", "1") == "1"
        self._fl = None
