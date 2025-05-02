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
        problem = self.humanizer.problem
        if problem != (self.store.kv_get("humanizer_problem") or ""):   # tell you once, not on every reload
            self.store.kv_set("humanizer_problem", problem)
            if problem:
                self.event("warn", problem)

    # ---------------- lazy parts ----------------
    @property
    def llm(self):
        if self._llm is None:
            try:
                self._llm = LLM(self.cfg)
            except SystemExit as e:  # e.g. no Anthropic key yet: report it, don't stop the app
                raise RuntimeError(str(e))
        return self._llm

    @property
    def wk(self):
        if self._wk is None:
            if self.cfg.browser_where == "yours":
                self._wk = YourBrowser(self.cfg)       # your browser, through BidPilot Connector
            else:
                pw = self.pw_provider() if self.pw_provider else None
                self._wk = Workana(self.cfg, self.vault.load_session(), pw=pw, saved_login=self.vault.load_session)
            self._wk.note = lambda text: self.event("info", text)
        return self._wk

    def save_session(self):
        if self._wk is not None and not getattr(self._wk, "yours", False):   # (your browser keeps its own login)
            try:
                self.vault.save_session(self._wk.session_state())
            except Exception as e:
                log.warning("Could not save the Workana session: %s", e)

    def close_browser(self, save=True):
        """save=False when its cookies must not overwrite a login that was just saved (one from your browser)."""
        if self._wk is not None:
            if save:
                self.save_session()
            try:
                self._wk.close()
            except Exception:
                pass
            self._wk = None

    def event(self, level, text, pid=None, url=None):
        (log.warning if level == "error" else log.info)(text)
        self.store.add_event(level, text, pid, url)

    @property
    def fl(self):
        if self._fl is None:
            fc = self.cfg.platforms.get("freelancer") or {}
            self._fl = FreelancerAPI(self.cfg.freelancer_token, fc.get("api_base") or "https://www.freelancer.com/api")
        return self._fl

    def set_paused(self, paused: bool):
        self.paused = paused
        self.store.kv_set("paused", "1" if paused else "0")
        if not paused:
            self.store.kv_set("pause_reason", "")
            self.store.kv_set("pause_help", "")
        self.on_pause_change(paused)

    def pause(self, reason, help_text=""):
        """Stop bidding because something needs you; the reason and what to do show on Today until you press Start."""
        self.set_paused(True)
        self.store.kv_set("pause_reason", reason)
        self.store.kv_set("pause_help", help_text)

    # ---------------- matching ----------------
    def hard_reasons(self, ev, text, prescreen=False):
        """Why a project is skipped whatever else it has: it mentions words you excluded, it's closed, it scores below
        your minimum (a short notification: 20 lower), or it's in a language you don't answer in."""
        f, out = self.cfg.filters, []
        low = (text or "").lower()
        for kw in f.get("exclude_keywords", []) or []:
            if kw and kw.lower() in low:
                out.append(f"excluded keyword '{kw}'")
                break
        if not ev.get("is_open", True):
            out.append("not open / already applied")
        need = int(f.get("min_score", 70)) - (20 if prescreen else 0)
        if (ev.get("score") or 0) < need:
            out.append(f"score {ev.get('score')} < {need}")
        langs = f.get("languages")
        if langs and ev.get("language") and ev["language"][:2].lower() not in langs:
            out.append(f"language {ev['language']}")
        return out

    def hard_reason(self, ev, text, prescreen=False):
        found = self.hard_reasons(ev, text, prescreen)
        return found[0] if found else None

    def safety(self, ev):
        """The project's safety score, 0-100, and what lowered it: 100 minus your safety points (Settings) for each
        red flag, by how serious Claude rates it, and for each client check the client fails. (Scam signs aren't
        counted: Scam protection decides about those.)"""
        pts = dict(DEFAULTS["filters"]["safety_points"])
        pts.update({k: v for k, v in (self.cfg.filters.get("safety_points") or {}).items()
                    if k in pts and isinstance(v, (int, float)) and not isinstance(v, bool)})
        lost = [(pts[sev], f"{text} ({sev})") for text, sev in red_flags_of(ev)]
        lost += [(pts["client"], problem) for problem in self.client_problems(ev)]
        lost = [(int(round(p)), why) for p, why in lost if p > 0]
        return {"score": max(0, 100 - sum(p for p, _ in lost)), "lost": [{"points": p, "why": w} for p, w in lost]}

    def safety_level(self):
        try:
            return max(0, min(100, int(self.cfg.filters.get("safety_level", 70))))
        except (TypeError, ValueError):
            return 70

    def soft_reasons(self, ev, platform):
        """(reasons, connects pool). What can still hold a project that scores your minimum: a safety score below
        your safety level (red flags, the client), the budget, the bids already, and your connects plan.
        They hold its proposal for you (BidPilot never sends it by itself), or skip it if you chose that."""
        f, out = self.cfg.filters, []
        sf = ev.get("safety") or self.safety(ev)
        level = self.safety_level()
        if sf["score"] < level:
            out.append(f"safety {sf['score']} < {level}: " + "; ".join(f"−{x['points']} {x['why']}" for x in sf["lost"]))
        if ev.get("budget_max_usd") is not None and ev["budget_max_usd"] < f.get("min_budget_usd", 0):
            out.append(f"budget {ev.get('budget_text') or ev['budget_max_usd']}")
        if ev.get("existing_bids") is not None and ev["existing_bids"] > f.get("max_existing_bids", 10 ** 6):
            out.append(f"{ev['existing_bids']} bids already")
        need, why_need, pool = self.score_needed(ev, platform)
        if need is None:
            out.append(why_need)
        elif (ev.get("score") or 0) < need:
            out.append(f"score {ev.get('score')} < {need}" + (f": {why_need}" if why_need else ""))
        return out, pool

    def passes_filters(self, ev, text, prescreen=False, platform="workana"):
        """(ok, why) by every check at once: ok means BidPilot may send it by itself."""
        hard = self.hard_reason(ev, text, prescreen)
        if hard:
            return False, hard
        if prescreen:
            return True, ev.get("reasons", "")
        soft, _ = self.soft_reasons(ev, platform)
        return (False, "; ".join(soft)) if soft else (True, ev.get("reasons", ""))

    def client_problems(self, ev):
        """Each client check the client fails, by your settings (Check the client first). Unknown facts never count
        against a client."""
        cc = self.cfg.client_check
        if not cc.get("enabled", True):
            return []
        c, out = ev.get("client") or {}, []
        num = (lambda x: x if isinstance(x, (int, float)) and not isinstance(x, bool) else None)
        rating, reviews, posted = num(c.get("rating")), num(c.get("reviews")), num(c.get("projects_posted"))
        floor = float(cc.get("min_rating") or 0)
        if floor and rating and (reviews or 0) > 0 and rating < floor:
            out.append(f"client rating {rating:g} < {floor:g}")
        if cc.get("require_payment_verified") and c.get("payment_verified") is False:
            out.append("client's payment method isn't verified")
        if cc.get("skip_new_clients") and (reviews is not None or posted is not None) and not reviews and (posted or 0) <= 1:
            out.append("new client with no history")
        hire, floor = num(c.get("hire_rate")), float(cc.get("min_hire_rate") or 0)
        if floor and hire is not None and (posted or 0) >= 3 and hire < floor:
            out.append(f"client hires on {hire:g}% of their projects (< {floor:g}%)")
        return out

    def client_problem(self, ev):
        found = self.client_problems(ev)
        return found[0] if found else None

    # ---------------- bid budget ----------------
    def pacing(self, platform="workana", now=None):
        """Your bids for this month, spread out so the good projects at the end of the month still get one."""
        b = self.cfg.bid_budget
        if platform == "workana" and self.cfg.connects.get("enabled", True):
            return {"enabled": False, "platform": platform}   # Workana uses connects (weekly + extra) instead
        if not b.get("enabled") or platform not in (b.get("platforms") or ["freelancer"]):
            return {"enabled": False, "platform": platform}
        now = now or datetime.now()
        day = max(1, min(31, int(b.get("renews_on_day") or 1)))

        def on(y, m):
            return datetime(y, m, min(day, calendar.monthrange(y, m)[1]))
        start = on(now.year, now.month)
        if start > now:
            start = on(now.year - 1, 12) if now.month == 1 else on(now.year, now.month - 1)
        end = on(start.year + 1, 1) if start.month == 12 else on(start.year, start.month + 1)
        total = int(b.get("monthly_bids") or 0)
        sent_cycle = self.store.sent_count(start.isoformat(timespec="seconds"), [platform])
        try:
            seen = json.loads(self.store.kv_get(f"bids_left:{platform}", "") or "null")
        except ValueError:
            seen = None
        if seen and seen.get("at", "") >= start.isoformat(timespec="seconds"):
            left, source = int(seen["n"]) - self.store.sent_count(seen["at"], [platform]), "site"
        elif total:
            left, source = total - sent_cycle, "plan"
        else:
            return {"enabled": False, "platform": platform, "reason": "Set how many bids you get per month."}
        left = max(0, left)
        base = total or (left + sent_cycle)
        reserve = math.ceil(base * float(b.get("reserve_percent") or 0) / 100)
        days_left = max(1, (end.date() - now.date()).days)
