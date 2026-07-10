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
        daily = max(1, math.ceil((left - reserve) / days_left)) if left > reserve else 0
        today = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
        sent_today = self.store.sent_count(today, [platform])
        strict = int(b.get("reserve_min_score") or 85)
        if left <= 0:
            state, min_score = "empty", None
        elif left <= reserve:
            state, min_score = "reserve", strict
        elif sent_today >= daily:
            state, min_score = "today-used", strict
        else:
            state, min_score = "ok", int(self.cfg.filters.get("min_score", 70))
        return {"enabled": True, "platform": platform, "left": left, "total": total, "reserve": reserve,
                "daily": daily, "sent_today": sent_today, "renews": end.date().isoformat(), "days_left": days_left,
                "state": state, "min_score": min_score, "source": source}

    def pacing_problem(self, ev, platform):
        need, why, _ = self.score_needed(ev, platform)
        if need is None:
            return why
        if (ev.get("score") or 0) < need:
            return f"saving connects: {why} (score {ev.get('score')} < {need})" if why else f"score {ev.get('score')} < {need}"
        return None

    # ---------------- Workana connects ----------------
    def account(self):
        try:
            return json.loads(self.store.kv_get("account", "") or "null")
        except ValueError:
            return None

    def connect_state(self, now=None):
        now = now or datetime.now()
        acc = self.account()
        start, _ = cx.cycle_for(acc, now)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
        return cx.state(acc, now,
                        lambda since: self.store.sent_from("weekly", since),
                        lambda since: self.store.sent_from("extra", since),
                        self.store.sent_from("weekly", today),
                        self.store.sent_from("extra", start.isoformat(timespec="seconds")))

    def plan(self):
        try:
            return json.loads(self.store.kv_get("connect_plan", "") or "null")
        except ValueError:
            return None

    def rules(self, st=None, with_plan=True):
        ap = self.cfg.autopilot
        st = st or self.connect_state()
        plan = self.plan() if with_plan and ap.get("enabled", True) else None
        return cx.rules_from(self.cfg.connects, self.cfg.filters.get("min_score", 70), ap.get("floor_score", 50), plan,
                             st.get("extra_left") if st.get("known") else None)

    def score_needed(self, ev, platform):
        """(minimum match score, why it differs from usual, connects pool) for this project right now.
        A minimum of None means: don't spend a connect/bid on it."""
        normal = int(self.cfg.filters.get("min_score", 70))
        if platform == "workana" and self.cfg.connects.get("enabled", True):
            st = self.connect_state()
            return cx.decide(st, self.rules(st), ev.get("score"), ev.get("category"), ev.get("existing_bids"))
        p = self.pacing(platform)   # monthly bid budget on other sites
        if not p.get("enabled"):
            return normal, None, None
        if p["state"] == "empty":
            return None, f"no bids left until {p['renews']}", None
        if p["state"] != "ok":
            why = "your reserve is for great matches" if p["state"] == "reserve" else "today's share of bids is used"
            return max(normal, p["min_score"]), why, None
        return normal, None, None

    def import_workana_profile(self, url=""):
        """Read your Workana profile and suggest an updated BidPilot profile. Nothing changes until you save it
        on the Profile page."""
        if not self.cfg.api_key:
            raise RuntimeError("Add your Anthropic API key (Keys & security) first.")
        if not url:
            self.wk.goto(DASHBOARD_URL)
            found = self.wk.profile_links()
            if not found:
                raise RuntimeError("Couldn't find your profile link on your Workana dashboard. On Workana, open your "
                                   "profile, copy its address and paste it here.")
            url = found[0]
        self.wk.goto(url)
        return self.suggest_from_workana_page(url, self.wk.body_text(40000), self.wk.outside_links())

    def suggest_from_workana_page(self, url, text, links):
        """Your Workana profile page, read in BidPilot's browser or sent by the connector from yours."""
        d = self.llm.profile_from_workana(self.cfg.profile, text, links, url)
        if not d.get("is_freelancer_profile"):
            raise RuntimeError(f"{url} doesn't look like a Workana freelancer profile. Paste your profile's address.")
        sug = self._save_suggestion(d, "workana", url, links)
        self.store.kv_set("workana_profile_url", url)          # next time, BidPilot opens it directly
        self.event("success", "Read your Workana profile: a suggested profile is waiting on the Profile page.")
        return sug

    def suggest_from_resume(self, name, doc):
        """doc from resume.read(): a PDF for Claude to read, or the text of a Word or text file."""
        d = self.llm.profile_from_resume(self.cfg.profile, name, text=doc.get("text"), pdf_b64=doc.get("pdf_b64"),
                                         links=doc.get("links"))
        if not d.get("is_freelancer_profile"):
            raise RuntimeError(f"{name} doesn't look like a resume or CV.")
        sug = self._save_suggestion(d, "resume", name, doc.get("links") if doc.get("kind") == "text" else None)
        self.event("success", f"Read your resume ({name}): a suggested profile is waiting on the Profile page.")
        return sug

    def _save_suggestion(self, d, source, where, links):
        new = str(d.get("profile") or "").strip()
        if len(new) < 200:
            raise RuntimeError("Claude's suggestion came back almost empty. Try again.")
        sug = {"made_at": datetime.now().isoformat(timespec="seconds"), "source": source,
               "url": where if source == "workana" else "", "file": where if source == "resume" else "",
               "owner": str(d.get("page_owner") or "")[:80], "text": new + "\n",
               "filled": [str(x)[:160] for x in (d.get("filled") or [])][:12],
               "missing": [str(x)[:120] for x in (d.get("still_missing") or [])][:12],
               "removed": dropped_lines(self.cfg.profile, new),
               "portfolio": portfolio_items(d.get("portfolio"), links)}
        self.store.kv_set("profile_suggestion", json.dumps(sug))
        return sug

    def survey_account(self):
        """Read connects, level, ranking (and your plan) from Workana: patterns first, Claude only if they fail."""
        c = self.cfg.connects
        now = datetime.now()
        found, plan, texts = None, {}, []
        for url in c.get("pages") or []:
            try:
                self.wk.goto(url)
            except (NotLoggedIn, AttentionNeeded):
                raise
            except Exception as e:
                log.info("Couldn't open %s: %s", url, e)
                continue
            text = self.wk.body_text()
            texts.append((url, text))
            p = cx.parse(text, now)
            if found is None and p and p.get("weekly_left") is not None:
                found = dict(p, source=url)
        old = self.account() or {}
        plan, plan_checked = {}, None
        if self.cfg.api_key:
            if found is None:   # Workana may have reworded the panel: Claude reads it
                for url, text in texts:
                    if not cx.LOOKS_LIKE.search(text):
                        continue
                    try:
                        d = self.llm.account(cx.snippet(text, 3000))
                    except Exception as e:
                        log.warning("Couldn't read the account with Claude: %s", e)
                        break
                    if d.get("found") and d.get("weekly_left") is not None:
                        found = {k: d[k] for k in ("weekly_left", "weekly_total", "extra", "level", "ranking")
                                 if d.get(k) not in (None, "")}
                        found["source"] = url
                        if d.get("plan"):
                            plan = {"plan": str(d["plan"])[:40], "plan_ends": str(d.get("plan_ends") or "")[:10]}
                        break
            week_ago = (now - timedelta(days=7)).isoformat(timespec="seconds")
            if found is not None and not plan and (old.get("plan_checked_at") or "") < week_ago:
                pages = [t for u, t in texts if "/plans" in u] or [t for u, t in texts if re.search(r"\bplan[oa]?\b", t, re.I)]
                if pages:
                    plan_checked = now.isoformat(timespec="seconds")   # at most once a week, found or not
                    try:
                        d = self.llm.account(pages[0][:6000])
                        if d.get("plan"):
                            plan = {"plan": str(d["plan"])[:40], "plan_ends": str(d.get("plan_ends") or "")[:10]}
                    except Exception as e:
                        log.warning("Couldn't read your plan with Claude: %s", e)
        if found is None:
            if self.store.kv_get("account_warned") != now.date().isoformat():
                self.store.kv_set("account_warned", now.date().isoformat())
                self.event("warn", "Couldn't find your connects on Workana's pages. Enter them in Settings, Workana "
                                   "connects, or add the address of the page that shows them.")
            return None
        acc = {**{k: old[k] for k in ("plan", "plan_ends", "plan_checked_at") if old.get(k)}, **found, **plan,
               "read_at": now.isoformat(timespec="seconds")}
        if plan_checked:
            acc["plan_checked_at"] = plan_checked
        self.store.kv_set("account", json.dumps(acc))
        key = (acc.get("weekly_left"), acc.get("weekly_total"), acc.get("extra"), acc.get("level"), acc.get("ranking"))
        if key != (old.get("weekly_left"), old.get("weekly_total"), old.get("extra"), old.get("level"), old.get("ranking")):
            bits = [f"{acc['weekly_left']} of {acc.get('weekly_total', '?')} weekly" if acc.get("weekly_left") is not None else "",
                    f"{acc['extra']} extra" if acc.get("extra") is not None else "",
                    acc.get("level") or "", (acc.get("ranking") or "").lower()]
            self.event("info", "Read your Workana account: " + ", ".join(b for b in bits if b) + ".")
        return acc

    def plan_facts(self, st, now):
        since90 = (now - timedelta(days=90)).isoformat(timespec="seconds")
        res = compute_results(self.store, 90, self.cfg.auto_reply.get("mode", "auto") != "off", now)
        cats = next((g["items"] for g in res["groups"] if g["dimension"] == "category"), [])
        return {
            "now": now.strftime("%A %Y-%m-%d %H:%M"),
            "connects": {k: st.get(k) for k in ("known", "weekly_left", "weekly_total", "extra_left", "renews_at",
                                                 "hours_left", "sent_today_weekly", "extra_this_week", "level",
                                                 "ranking", "plan", "plan_ends")},
            "daily_proposal_limit": self.cfg.lim("max_bids_per_day", 10),
            "send_mode": self.cfg.mode,
            "your_current_rules": self.rules(st, with_plan=False),
            "limits_you_must_respect": {"lowest_score_allowed": int(self.cfg.autopilot.get("floor_score", 50)),
                                        "highest_score": 98},
            "projects_checked_last_7_days_by_score": self.store.score_flow((now - timedelta(days=7)).isoformat(timespec="seconds")),
            "answers_tracked": res["tracking"],
            "results_last_90_days": {**self.store.outcomes_by(since90),
                                     "by_kind_of_work": {i["key"]: {"sent": i["sent"], "answered": i["replied"], "hired": i["hired"]}
                                                         for i in cats}},
        }

    def make_plan(self, force=False, now=None):
        """The autopilot: Claude plans how to spend connects (once a day, and after Monday's renewal)."""
        ap = self.cfg.autopilot
        if not ap.get("enabled", True) or not self.cfg.connects.get("enabled", True):
            return None
        now = now or datetime.now()
        start, _ = cx.cycle_for(self.account(), now)
        old = self.plan()
        if not force and old:
            try:
                age = (now - datetime.fromisoformat(old["made_at"])).total_seconds() / 3600
            except (KeyError, ValueError):
                age = 1e9
            if age < float(ap.get("every_hours") or 24) and old.get("cycle") == start.date().isoformat():
                return old
        if not self.cfg.api_key:
            return old
        st = self.connect_state(now)
        d = self.llm.plan_connects(self.plan_facts(st, now))
        raw = {k: d.get(k) for k in ("normal_min_score", "leftover_min_score", "leftover_hours", "extra_min_score",
                                     "extra_per_week", "max_bids_low_match")}
        raw["category_adjust"] = {x.get("category"): x.get("delta") for x in d.get("category_adjust") or [] if isinstance(x, dict)}
        rules = cx.bounded({**cx.DEFAULT_RULES, **{k: v for k, v in raw.items() if v is not None}},
                           self.cfg.autopilot.get("floor_score", 50), st.get("extra_left") if st.get("known") else None)
        plan = {"made_at": now.isoformat(timespec="seconds"), "cycle": start.date().isoformat(), "rules": rules,
                "summary": str(d.get("summary") or "")[:700], "advice": [str(a)[:300] for a in (d.get("advice") or [])[:3]]}
        self.store.kv_set("connect_plan", json.dumps(plan))
        self.event("info", f"New connects plan: {plan['summary']}")
        return plan

    def remember_bids_left(self, draft, platform):
        n = draft.get("bids_left")
        if isinstance(n, int) and not isinstance(n, bool) and 0 <= n < 100000:
            self.store.kv_set(f"bids_left:{platform}", json.dumps({"n": n, "at": datetime.now().isoformat(timespec="seconds")}))

    # ---------------- drafting ----------------
    def pick_portfolio(self, ev, project_text, limit=8):
        items = self.store.portfolio()
        if len(items) <= limit:
            return items
        words = (lambda t: {w for w in re.findall(r"[a-zà-ú0-9+#.]{3,}", (t or "").lower())})
        target = words(project_text[:4000] + " " + (ev.get("title") or ""))
        items.sort(key=lambda p: -len(words(f"{p['title']} {p.get('description', '')} {p.get('tags', '')}") & target))
        return items[:limit]

    def draft_context(self, ev, project_text):
        learned = None
        if (self.cfg.pricing.get("strategy") or "auto") == "auto":
            since = (datetime.now() - timedelta(days=180)).isoformat(timespec="seconds")
            learned = learned_position(self.store.results_rows(since))
        hint, price = price_suggest(ev, self.cfg.pricing, learned)
        examples = winning_examples(self.store, ev.get("category"), ev.get("language")) \
            if self.cfg.learning.get("use_examples", True) else []
        return {"price_hint": hint, "portfolio": self.pick_portfolio(ev, project_text),
                "include_links": bool(self.cfg.portfolio.get("include_links")), "examples": examples}, price

    def _make_draft(self, project_text, form, ctx, language=None):
        """Claude writes the proposal; free text goes through the humanizer (if on)."""
        draft = self.llm.draft(project_text, form, **ctx)
        notes = [draft.get("notes", "")]
        free = set(draft.get("free_text_idx", []))
        original_message = draft.get("proposal_text")
        lang = (language or "")[:2].lower() or None
        for item in draft["values"]:
            if item["idx"] in free:
                new, note = self.humanizer.humanize(str(item["value"]), draft.get("must_keep", []), language=lang)
                if new != item["value"] and item["value"] == draft.get("proposal_text"):
                    draft["proposal_text"] = new
                item["value"] = new
                if note and note != "humanized":
                    notes.append(f"field {item['idx']}: {note}")
        draft["notes"] = " | ".join(n for n in notes if n)
        draft["message_idx"] = self._message_idx(form, draft, original_message)
        if draft["message_idx"] is not None:  # what gets sent, after humanizing
            for v in draft["values"]:
                if v["idx"] == draft["message_idx"]:
                    draft["proposal_text"] = str(v["value"])
        return draft

    def check_draft(self, project_text, form, draft, ev, pid):
        """Problems that should be fixed before sending: (list of problems, details)."""
        problems, info = [], {}
        text = draft.get("proposal_text") or ""
        allowed = self.cfg.profile
        if self.cfg.portfolio.get("include_links"):
            allowed += " " + " ".join(p.get("link") or "" for p in self.store.portfolio())
        contact = contact_problem(text, allowed, strict=False)
        if contact:
            problems.append(f"Remove {contact}: the sites forbid contact details and outside links in proposals.")
        filled = {int(v["idx"]) for v in draft.get("values", []) if str(v.get("value", "")).strip()}
        for f in form["fields"]:
            if f.get("required") and f["kind"] not in ("button", "checkbox", "radio", "file") and f["idx"] not in filled:
                problems.append(f"Fill the required field “{f.get('label') or f['idx']}”.")
        qc = self.cfg.quality_check
        if qc.get("enabled", True) and text:
            r = self.llm.review(project_text, form, draft.get("values", []), text)
            info.update(score=r.get("score"), issues=(r.get("issues") or [])[:6])
            if r.get("invented_facts"):
                problems.append("Remove claims the profile doesn't support: " + "; ".join(r["invented_facts"][:4]))
            if not r.get("answers_all_questions", True):
                problems.append("Answer every question and follow every instruction in the listing.")
            if (r.get("score") or 0) < int(qc.get("min_score") or 75):
                problems += (r.get("issues") or ["Make it more specific to this project."])[:4]
        dc = self.cfg.duplicate_check
        if dc.get("enabled", True) and text:
            since = (datetime.now() - timedelta(days=int(dc.get("days") or 30))).isoformat(timespec="seconds")
            score, other, title = most_similar(text, self.store.sent_proposals(since, exclude_pid=pid))
            info["similar"] = {"score": round(score, 2), "pid": other, "title": title}
            if score >= float(dc.get("threshold") or 0.5):
                problems.append(f"It's too similar ({round(100 * score)}%) to your proposal for “{title}”. Write it "
                                "fresh: a different opening, structure and wording; keep the facts.")
        return problems, info

    def prepare(self, project_text, bid_url, ev, pid=None, site=WORKANA, form=None):
        """Open the form, draft, check, revise once if needed, fill. Returns (form, draft).
        form: given for API sites (no browser)."""
        if form is None:
            form = self.wk.open_form(bid_url, site)
        ctx, price = self.draft_context(ev, project_text)
        if form.get("api") and price.get("target") and form.get("rate") and form.get("currency") != "USD":
            local = price["target"] / form["rate"]
            ctx["price_hint"] += f"\nThe form takes {form['currency']}: ${price['target']:g} is about {local:,.0f} {form['currency']}."
        draft = self._make_draft(project_text, form, ctx, ev.get("language"))
        problems, info = self.check_draft(project_text, form, draft, ev, pid)
        revised = False
        if problems:
            log.info("Draft needs work (%s); revising once", "; ".join(problems)[:300])
            d2 = self._make_draft(project_text, form, dict(ctx, feedback=problems, previous=draft.get("proposal_text")),
                                  ev.get("language"))
            p2, i2 = self.check_draft(project_text, form, d2, ev, pid)
            revised = True
            if len(p2) <= len(problems):
                draft, problems, info = d2, p2, i2
        draft["quality"] = dict(info, problems=problems, revised=revised)
        draft["needs_review"] = "; ".join(problems)[:700] if problems else ""
        draft["suggested_price_usd"] = price.get("target")
        if not form.get("api"):
            try:
                self.wk.fill(form, draft["values"])
            except WindowClosed:
                # the window went away while Claude was writing: open the form again, same answers
                form = self.refill(dict(draft, form_fields=form["fields"]), bid_url, site)
        return form, draft

    @staticmethod
    def _message_idx(form, draft, original):
        kinds = {f["idx"]: f["kind"] for f in form["fields"]}
        for v in draft["values"]:
            if v["value"] in (draft.get("proposal_text"), original):
                return v["idx"]
        texts = [v for v in draft["values"] if kinds.get(v["idx"]) in ("textarea", "richtext")]
        return max(texts, key=lambda v: len(str(v["value"])))["idx"] if texts else None

    def refill(self, draft, bid_url, site=WORKANA):
        """Re-open the form later (approval) and put the approved values back."""
        if draft.get("api_project"):
            return bid_form(draft["api_project"])
        form = self.wk.open_form(bid_url, site)
        old = {f["idx"]: (f["kind"], f.get("label", "")[:40]) for f in draft["form_fields"]}
        new = {f["idx"]: (f["kind"], f.get("label", "")[:40]) for f in form["fields"]}
        for item in draft["values"]:
            if old.get(item["idx"]) != new.get(item["idx"]):
                raise RuntimeError("The proposal form changed since the draft was made; not sent, for safety.")
        self.wk.fill(form, draft["values"])
        return form

    def summary(self, pid, ev, draft, url, header):
        price = f" · price {draft['price_usd']}" if draft.get("price_usd") else ""
        site = NAMES.get(draft.get("platform") or "workana", "")
        q = draft.get("quality") or {}
        quality = f" · quality {q['score']}" if q.get("score") is not None else ""
        held = f"\n⚠️ Held for you: {draft['needs_review']}" if draft.get("needs_review") else ""
        if draft.get("flags"):
            held += "\n⚠️ Doesn't pass: " + "; ".join(draft["flags"])
        if draft.get("asked"):
            held += "\n✍️ You asked for this proposal."
        safe = f" · safety {ev['safety']['score']}" if isinstance(ev.get("safety"), dict) else ""
        return (f"{header} #{pid} ({site}): {ev.get('title', '')}\n{url}\n"
                f"Score {ev.get('score')}{safe}{quality} · {ev.get('budget_text') or 'budget n/a'} · "
                f"bids {ev.get('existing_bids', 'n/a')}{price}{held}\n\n"
                f"{draft['proposal_text']}\n\n{('Notes: ' + draft['notes']) if draft.get('notes') else ''}")

    # ---------------- sending ----------------
    def wait_between_sends(self):
        last = float(self.store.kv_get("last_submit_ts", "0"))
        gap = random.uniform(self.cfg.lim("min_delay_seconds", 90), self.cfg.lim("max_delay_seconds", 300))
        end = last + gap
        if end > time.time():
            log.info("Waiting %.0fs before the next submission", end - time.time())
        while time.time() < end:
            if self.interrupted():
                raise Interrupted()
            time.sleep(1)

    def send(self, pid, form, draft, ev, url):
        title = ev.get("title", "")
        if self.store.submitted_today() >= self.cfg.lim("max_bids_per_day", 10):
            self.store.update(pid, status="cap-reached", note="Daily limit reached; not sent.")
            self.event("warn", f"Daily limit reached; not sent: {title}", pid, url)
            self.tg.send(f"Daily cap reached; not sent #{pid}: {title}\n{url}")
            return
        try:
            self.wait_between_sends()
        except Interrupted:
            self.store.update(pid, status="awaiting", note="Stopped before sending. Send it from Review.")
            self.event("warn", f"Stopped before sending; moved to Review: {title}", pid, url)
            return
        if form.get("api"):
            ok, msg, shot = self._send_api(draft)
        else:
            try:
                ok, msg = self._submit_in_window(form, draft, url)
            except WindowClosed:
                self.store.update(pid, status="awaiting", note="Not sent: BidPilot's browser window was closed just "
                                                               "before sending. Send it from Review.")
                self.event("warn", f"Not sent because the window was closed; it's in Review: {title}", pid, url)
                self.tg.send(self.summary(pid, ev, draft, url, "🟡 Not sent (the window was closed). Send?"),
                             buttons=[("Send", f"send:{pid}"), ("Skip", f"skip:{pid}")])
                return
            shot = self.wk.screenshot(f"{pid}-after-send")
        if ok:
            self.store.kv_set("last_submit_ts", time.time())
            pool = None
            if (draft.get("platform") or "workana") == "workana":
                st = self.connect_state()
                pool = "extra" if st.get("known") and st["weekly_left"] <= 0 and st.get("extra_left") else "weekly"
            self.store.update(pid, status="submitted", note=msg, draft=draft, pool=pool,
                              sent_at=datetime.now().isoformat(timespec="seconds"))
            self.event("success", f"Proposal sent: {title}", pid, url)
            self.tg.send(self.summary(pid, ev, draft, url, "✅ Sent"))
        else:
            self.store.update(pid, status="send-failed", note=msg)
            self.event("error", f"Couldn't send: {title}. {msg}", pid, url)
            self.tg.send(f"⚠️ Send failed #{pid}: {title}\n{url}\n{msg}", photo=shot)

    def _submit_in_window(self, form, draft, url):
        try:
            return self.wk.submit(form, draft.get("submit_idx"))
        except WindowClosed:
            # nothing was clicked yet: open the form in a new window, put the same answers back, then send
            form = self.refill(draft, draft.get("bid_url") or url, SITES.get(draft.get("platform") or "workana", WORKANA))
            return self.wk.submit(form, draft.get("submit_idx"))

    def _send_api(self, draft):
        """Place a bid through the Freelancer.com API. Returns (ok, message, screenshot=None)."""
        p = draft["api_project"]
        try:
            amount, period, desc = read_bid(draft["values"], p)
            fc = self.cfg.platforms.get("freelancer") or {}
            res = self.fl.place_bid(p["id"], amount, period, desc, fc.get("milestone_percentage", 100))
        except (FreelancerError, ValueError) as e:
            return False, str(e), None
        draft["bid_id"] = res.get("id")
        draft["price_usd"] = fl_usd(amount, p) or draft.get("price_usd")
        return True, f"Bid placed on Freelancer.com: {amount:g} {p['currency']}, {period} days.", None

    def handle_project(self, slug, url, source="search", feed_text=None, dry_run=False, platform="workana",
                       data=None, posted=None, write=False):
        """write: you asked for this proposal, so it's written whatever the checks say, and waits for you."""
        if platform == "freelancer":
            return self.handle_api_project(slug, url, source, data, dry_run, posted, write=write)
        site = SITES.get(platform, WORKANA)
        # 1. pre-screen with the notification text, so mismatches never open the site
        if feed_text and self.cfg.job_feed.get("prescreen", True) and len(feed_text) > 120 and not write:
            h0 = scam_hints(feed_text)
            ev0 = self.llm.evaluate(feed_text, notification=True, site=site.name, hints=[l for _, l in h0])
            self._scam_merge(ev0, h0)
            if ev0["scam_risk"] == "high" and self.cfg.scam.get("likely", "hold") == "skip":
                pid = self.store.add(slug, url, ev0, "skipped", source, feed_text)
                self.store.update(pid, platform=platform, scam_risk="high", category=ev0.get("category"),
                                  note=f"Possible scam (from the notification): {self._signals(ev0)}")
                self._scam_alert(pid, ev0, url, skipped=True)
                return
            # only what skips a project whatever else it has (the full page decides the rest)
            why = self.hard_reason(ev0, feed_text, prescreen=True)
            ok = why is None
            if not ok:
                pid = self.store.add(slug, url, ev0, "skipped", source, feed_text)
                self.store.update(pid, note=f"Pre-screen (from the notification): {why}", platform=platform,
                                  category=ev0.get("category"))
                self.event("info", f"Skipped from the notification: {ev0.get('title') or slug} ({why})", pid, url)
                return

        # 2. the real project page
        text, bid_url = self.wk.read_project(url, site)
        h = scam_hints(text)
        ev = self.llm.evaluate(text, site=site.name, hints=[l for _, l in h])
        self._scam_merge(ev, h)
        return self._after_evaluation(slug, url, source, feed_text, dry_run, platform, ev, text, bid_url=bid_url,
                                      site=site, posted=posted, write=write)

    def handle_api_project(self, slug, url, source, data, dry_run=False, posted=None, write=False):
        """A Freelancer.com project: read through the API, bid through the API (no browser)."""
        p = data or self.fl.project_by_url(url)
        text = page_text(p)
        h = scam_hints(text)
        ev = self.llm.evaluate(text, site="Freelancer.com", hints=[l for _, l in h])
        self._scam_merge(ev, h)
        # the API's numbers are more reliable than reading them back from text
        for k, v in (("budget_min_usd", p.get("budget_min_usd")), ("budget_max_usd", p.get("budget_max_usd")),
                     ("existing_bids", p.get("bid_count"))):
            if v is not None:
                ev[k] = v
        if p.get("type") in ("fixed", "hourly"):
            ev["budget_type"] = p["type"]
        if p.get("client"):
            ev["client"] = {**(ev.get("client") or {}), **p["client"]}
        return self._after_evaluation(p["slug"], p["url"], source, None, dry_run, "freelancer", ev, text,
                                      api_project=p, posted=p.get("posted") or posted, write=write)

    @staticmethod
    def _scam_merge(ev, found, in_message=False):
        """Claude's scam judgment, never lower than what the patterns alone justify."""
        ev["scam_risk"] = worst(ev.get("scam_risk"), floor_risk(found, in_message))
        sig = list(ev.get("scam_signals") or [])
        for _, label in found:
            if ev["scam_risk"] in ("medium", "high") and label not in sig:
                sig.append(label)
        ev["scam_signals"] = sig[:6]

    @staticmethod
    def _signals(ev):
        return "; ".join(ev.get("scam_signals") or []) or "scam signs"

    def _scam_alert(self, pid, ev, url, skipped):
        what = "skipped, no connect spent" if skipped else "waiting for you, not sent"
        text = f"Possible scam ({what}): {ev.get('title') or url}. {self._signals(ev)}."
        self.event("attention", text, pid, url)
        if self.cfg.scam.get("alert", True):
            self.tg.send(f"⚠️ {text}\n{url}\nDon't contact or pay anyone outside Workana. If you agree it's a scam, "
                         "report the project on Workana.",
                         buttons=[("✍️ Write it anyway", f"write:{pid}")] if skipped else None)

    def _after_evaluation(self, slug, url, source, feed_text, dry_run, platform, ev, text, bid_url=None, site=None,
                          api_project=None, posted=None, write=False):
        """Skip, or write the proposal. A project that scores your minimum always gets one: if a check flags it, the
        draft waits for you with the reasons (BidPilot never sends it by itself), unless you chose to skip those.
        With write (you asked for it), nothing skips it: the reasons are shown and the draft waits for you."""
        ev["safety"] = self.safety(ev)
        risk = ev.get("scam_risk") or "none"
        sc = self.cfg.scam
        scam_skip = not write and ((risk == "high" and sc.get("likely", "hold") == "skip") or
                                   (risk == "medium" and sc.get("possible", "hold") == "skip"))
        scam_flag = risk == "high" or (risk == "medium" and sc.get("possible", "hold") != "allow")
        hard = self.hard_reason(ev, text)
        soft, pool = self.soft_reasons(ev, platform) if (write or not (hard or scam_skip)) else ([], None)
        scam_why = [f"possible scam: {self._signals(ev)}"] if scam_flag else []    # (Scam protection decides those)
        if write:     # every reason, once each
            why, flags = None, list(dict.fromkeys(self.hard_reasons(ev, text) + scam_why + soft))
        elif hard:
            why, flags = hard, []
        elif scam_skip:
            why, flags = f"possible scam: {self._signals(ev)}", []
        elif soft and self.cfg.filters.get("on_fail", "hold") == "skip":
            why, flags = "; ".join(soft), []
        else:
            why, flags = None, scam_why + soft
        ok = why is None
        pid = self.store.add(slug, url, ev, "matched" if ok else "skipped", source, feed_text)
        meta = {"platform": platform, "category": ev.get("category"), "language": (ev.get("language") or "")[:2],
                "scam_risk": risk if risk != "none" else None}
        if posted:
            meta["posted_at"] = posted
        elif isinstance(ev.get("posted_minutes_ago"), int):
            meta["posted_at"] = (datetime.now() - timedelta(minutes=ev["posted_minutes_ago"])).isoformat(timespec="seconds")
        self.store.update(pid, **meta)
        title = ev.get("title") or slug
        if scam_skip:
            self.store.update(pid, note=f"Possible scam: {self._signals(ev)}")
            self._scam_alert(pid, ev, url, skipped=True)
            return
        if not ok:
            self.store.update(pid, note=why)
            self.event("info", f"Skipped: {title} ({why})", pid, url)
            return
        if write:
            self.event("info", f"Writing the proposal you asked for: {title}", pid, url)
        else:
            self.event("info", f"Match {ev['score']}: {title}" + (f" (with {pool} connects)" if pool == "extra" else "")
                       + (f". Held for you: {'; '.join(flags)}" if flags else ""), pid, url)
        if api_project is None and not bid_url:
            self.store.update(pid, status="no-bid-button", note="No bid button (closed, or already applied).")
            self.event("warn", f"No bid button on {title} (closed or already applied)", pid, url)
            return
        mode = "dry-run" if dry_run else self.cfg.mode
        if mode == "auto" and not (flags or write) and self.store.submitted_today() >= self.cfg.lim("max_bids_per_day", 10):
            self.store.update(pid, status="cap-reached", note="Daily limit reached.")
            self.event("warn", f"Daily limit reached; not drafted: {title}", pid, url)
            return
        try:
            if api_project is not None:
                form, draft = self.prepare(text, None, ev, pid, form=bid_form(api_project))
            else:
                form, draft = self.prepare(text, bid_url, ev, pid, site or WORKANA)
        except NotLoggedIn:
            self.store.update(pid, status="queued", note="Waiting for you to log in.")
            raise
        except AttentionNeeded:
            self.store.update(pid, status="queued", note="Waiting: the site needs you (see the alert).")
            raise
        except Exception as e:
            self.store.update(pid, status="draft-failed", note=str(e))
            self.event("error", f"Couldn't prepare a proposal for {title}: {e}", pid, url)
            self.tg.send(f"⚠️ Could not prepare #{pid}: {title}\n{url}\n{e}")
            return
        shot = None if form.get("api") else self.wk.screenshot(f"{pid}-filled")
        draft["form_fields"] = form["fields"]
        draft["bid_url"] = bid_url
        draft["platform"] = platform
        if api_project is not None:
            draft["api_project"] = api_project
            amount = next((v["value"] for v in draft["values"] if int(v["idx"]) == 1), None)
            try:
                draft["price_usd"] = fl_usd(float(re.sub(r"[^\d.]", "", str(amount))), api_project) or draft.get("price_usd")
            except ValueError:
                pass
        self.remember_bids_left(draft, platform)
        self.store.update(pid, draft=draft, price_usd=draft.get("price_usd"),
                          price_position=price_position(draft.get("price_usd"), ev))

        if flags or write:
            draft["flags"] = flags          # why it waits for you (shown in Review); never sent by BidPilot itself
            draft["asked"] = bool(write)
            self.store.update(pid, draft=draft)
        if scam_flag:
            self._scam_alert(pid, ev, url, skipped=False)
        held = draft.get("needs_review")
        why_held = ("You asked for this proposal" if write else "") + \
                   ((". " if write else "") + "Doesn't pass: " + "; ".join(flags) if flags else "")
        if mode == "dry-run":
            self.store.update(pid, status="dry-run", note="Draft only (dry run). You can send it from Review."
                              + (f" {why_held}." if why_held else "") + (f" Check found: {held}" if held else ""))
            self.event("info", f"Draft ready (dry run, not sent): {title}", pid, url)
            self.tg.send(self.summary(pid, ev, draft, url, "📝 Dry run (not sent)"), photo=shot)
        elif mode == "approve" or held or flags or write:
            note = "; ".join(x for x in (
                f"Held for you: {why_held}" if why_held else "",
                f"Held for you by the check before sending: {held}" if held else "")
                if x) or "Waiting for your approval."
            self.store.update(pid, status="awaiting", note=note)
            self.event("attention", f"{'Held for you' if (held or flags or write) else 'Waiting for your approval'}: {title}", pid, url)
            self.tg.send(self.summary(pid, ev, draft, url, "🟡 Approve?"),
                         buttons=[("Send", f"send:{pid}"), ("Skip", f"skip:{pid}")])
        else:
            self.send(pid, form, draft, ev, url)

    def approve(self, pid, values=None):
        """Send a reviewed draft, optionally with your edits: values = [{"idx", "value"}]."""
        p = self.store.get(pid)
        if not p or not p.get("draft") or p["status"] not in ("awaiting", "dry-run", "send-failed", "cap-reached"):
            self.tg.send(f"#{pid} has no draft waiting to be sent.")
            return False, "This project has no draft waiting to be sent."
        draft, ev = json.loads(p["draft"]), json.loads(p["evaluation"] or "{}")
        if values:
            kinds = {f["idx"]: f["kind"] for f in draft["form_fields"]}
            current = {v["idx"]: v for v in draft["values"]}
            for item in values:
                idx = int(item["idx"])
                if idx in current and kinds.get(idx) in EDITABLE:
                    current[idx]["value"] = str(item["value"])
            if draft.get("message_idx") in current:
                draft["proposal_text"] = current[draft["message_idx"]]["value"]
            self.store.update(pid, draft=draft)
        try:
            form = self.refill(draft, draft["bid_url"], SITES.get(draft.get("platform") or "workana", WORKANA))
        except (NotLoggedIn, AttentionNeeded):
            raise
        except Exception as e:
            self.store.update(pid, status="send-failed", note=str(e))
            self.event("error", f"Couldn't send {ev.get('title', '')}: {e}", pid, p["url"])
            return False, str(e)
        self.send(pid, form, draft, ev, p["url"])
        p = self.store.get(pid)
        return p["status"] == "submitted", p.get("note") or ""

    # ---------------- sources ----------------
    def search_new(self, urls=None, site=WORKANA):
        """New project links from your saved searches on a site."""
        out = []
        for search in (self.cfg.search_urls if urls is None else urls):
            for slug, url in self.wk.list_projects(search, site):
                if not self.store.seen(slug) and slug not in [s for s, _ in out]:
                    out.append((slug, url))
                if len(out) >= self.cfg.lim("max_new_projects_per_cycle", 15):
                    return out
        return out

    def freelancer_new(self):
        """New Freelancer.com projects matching your search (API)."""
        fc = self.cfg.platforms.get("freelancer") or {}
        last = float(self.store.kv_get("fl_last_search", "0") or 0)
        since = int(last - 900) if last else int(time.time() - 6 * 3600)
        limit = max(1, int(fc.get("max_per_check") or 10))
        found = self.fl.search(fc.get("query", ""), fc.get("project_types") or (), fc.get("min_avg_price") or 0,
                               fc.get("jobs") or (), limit=min(100, limit * 3), since=since)
        self.store.kv_set("fl_last_search", time.time())
        out = [p for p in found if p.get("id") and not self.store.seen(p["slug"])]
        return out[:limit]

    def freelancer_awards(self):
        """Has a client awarded one of your Freelancer.com bids?"""
        since = (datetime.now() - timedelta(days=45)).isoformat(timespec="seconds")
        rows = {}
        for r in self.store.awaiting_awards(since):
            try:
                bid = json.loads(r["draft"] or "{}").get("bid_id")
            except ValueError:
                bid = None
            if bid:
                rows[int(bid)] = r
        if not rows:
            return 0
        n = 0
        for b in self.fl.bids(list(rows)):
            r = rows.get(int(b.get("id") or 0))
            if r and awarded(b) and self.store.set_outcome(r["slug"], "hired"):
                n += 1
                self.on_hired(r["id"], platform="freelancer",
                              note="Accept the award on Freelancer.com to start the project.")
        return n

    # ---------------- messages ----------------
    def poll_telegram(self):
        self.tg_offset, items = self.tg.updates(self.tg_offset)
        self.store.kv_set("tg_offset", self.tg_offset)
        for kind, data, cb in items:
            if kind == "button" and ":" in data:
                action, pid = data.split(":", 1)
                self.tg.ack(cb, "OK")
                if action == "send":
                    self.approve(int(pid))
                elif action == "skip":
                    self.store.update(int(pid), status="skipped-by-you", note="Skipped from Telegram.")
                elif action == "write":
                    p = self.store.get(int(pid))
                    if p and self.enqueue:
                        self.enqueue({"slug": p["slug"], "url": p["url"], "source": "manual", "force": True,
                                      "write": True, "platform": p.get("platform") or "workana"})
                        self.tg.send(f"✍️ Writing the proposal for #{pid}. It waits for you in Review.")
                elif action == "rsend":
                    ok, msg = self.send_reply(int(pid))
                    if not ok:
                        self.tg.send(msg)
                elif action == "rskip":
                    self.store.reply_update(int(pid), status="skipped", note="Skipped from Telegram.")
            elif kind == "text":
                cmd = data.strip().lower()
                if cmd == "/pause":
                    self.set_paused(True)
                    self.tg.send("Paused. Messages are still checked. /resume to continue bidding.")
                elif cmd == "/resume":
                    self.set_paused(False)
                    self.tg.send("Resumed.")
                elif cmd == "/status":
                    self.tg.send(f"Mode {self.cfg.mode}{' (paused)' if self.paused else ''} · "
                                 f"sent today {self.store.submitted_today()} · {self.store.status_counts()}")

    def check_messages(self):
        if self.cfg.check_inbox and self.cfg.auto_reply.get("mode", "auto") == "off":
            try:
                snap = self.wk.inbox_text(self.cfg.inbox_url)
                self.on_login_ok()
                h = hashlib.sha1(snap.encode()).hexdigest()
                old = self.store.kv_get("inbox_snapshot")
                if old is None:
                    self.store.kv_set("inbox_snapshot", snap)
                elif h != hashlib.sha1(old.encode()).hexdigest():
                    for m in self.llm.new_inbox_messages(old, snap):
                        text = (f"Workana message from {m['from']}"
                                f"{' about ' + m['project'] if m.get('project') else ''}: {m['snippet']}")
                        self.event("attention", text, url=self.cfg.inbox_url)
                        self.tg.send(f"💬 {text}\n{self.cfg.inbox_url}")
                    self.store.kv_set("inbox_snapshot", snap)
            except NotLoggedIn:
                raise
            except Exception as e:
                log.warning("Inbox check failed: %s", e)
        for m in self.mail.check():
            self.event("attention", f"Email: {m['subject']}")
            self.tg.send(f"📧 {m['subject']}\nFrom: {m['from']}\n\n{m['snippet']}")

    # ---------------- replies to clients ----------------
    def _proposal_for(self, slugs):
        """What we told the client: the proposal sent for this project, if we know it."""
        for slug in slugs:
            p = self.store.by_slug(slug)
            if p and p.get("draft"):
                d = json.loads(p["draft"])
                price = f"\nPrice offered: {d['price_usd']}" if d.get("price_usd") else ""
                return p.get("title") or slug, f"Project: {p.get('title') or slug}{price}\n\n{d.get('proposal_text', '')}"
        return "", None

    def reply_cycle(self, preview=False, limit=5):
        """Look for new client messages and answer them (according to the reply mode)."""
        ar = self.cfg.auto_reply
        convs = self.wk.list_conversations(self.cfg.inbox_url, ar.get("conversation_link_pattern") or DEFAULT_CONV_PATTERN)
        self.on_login_ok()
        if not convs and self.store.kv_get("warned_no_conversations") is None:
            self.store.kv_set("warned_no_conversations", "1")
            self.event("warn", "No conversations found in your Workana inbox. If you do have messages, use "
                               "Messages, Preview replies, and check the conversation link pattern in Settings.")
        if preview:
            return [self.handle_conversation(c["url"], preview=True) for c in convs[:limit]]
        first_run = self.store.kv_get("conv_baseline") is None
        changed = []
        for c in convs:
            c["hash"] = hashlib.sha1(c["preview"].encode()).hexdigest()
            row = self.store.conv_get(c["url"])
            if row is None or row.get("preview_hash") != c["hash"]:
                changed.append(c)
        if first_run:
            for c in changed:
                self.store.conv_set(c["url"], preview_hash=c["hash"])
            self.store.kv_set("conv_baseline", time.time())
            self.event("info", f"Watching your Workana messages ({len(convs)} conversations). BidPilot answers "
                               "new client messages from now on; existing ones are left as they are.")
            return []
        self.reply_backlog = len(changed) > limit  # the rest are handled on a check soon after
        out = []
        for c in changed[:limit]:
            try:
                out.append(self.handle_conversation(c["url"]))
            except NotLoggedIn:
                raise
            except Exception as e:
                log.exception("Conversation %s failed", c["url"])
                fails = int(self.store.kv_get(f"conv_fail:{c['url']}", "0")) + 1
                self.store.kv_set(f"conv_fail:{c['url']}", fails)
                if fails < 3:
                    self.event("error", f"Couldn't handle a client message (will try again): {e}", url=c["url"])
                    continue  # not marked as handled: tried again on the next check
                self.event("error", f"Couldn't handle a client message after 3 tries, so it was skipped: {e}. "
                                    "Open the conversation in Workana.", url=c["url"])
            self.store.kv_set(f"conv_fail:{c['url']}", 0)
            self.store.conv_set(c["url"], preview_hash=c["hash"])  # handled (or given up on)
        return out

    def handle_conversation(self, url, preview=False):
        ar = self.cfg.auto_reply
        my_name = ar.get("my_name", "")
        override = _code((self.store.conv_get(url) or {}).get("language_override")) or None
        text, slugs = self.wk.read_thread(url)
        proj_title, proposal = self._proposal_for(slugs)
        d = self.llm.reply(text, proposal, my_name, LLM.language_rule(ar, override))
        who = d.get("last_message_from")
        if not preview:
            self.track_conversation(url, slugs, d, text, proj_title)
        if who != "client" or not d.get("client_message", "").strip():
            return {"url": url, "action": "none", "why": f"the last message is from {who}"}
        chash = hashlib.sha1(_norm(d["client_message"]).encode()).hexdigest()
        conv = self.store.conv_get(url) or {}
        last_open = self.store.replies_open_for(url)
        if not preview and (conv.get("last_client_hash") == chash or
                            any(same_message(r["client_message"], d["client_message"]) for r in last_open)):
            return {"url": url, "action": "none", "why": "already handled"}
        client = d.get("client_name") or "the client"
        project = d.get("project") or proj_title
        found = scam_hints(d.get("client_message") or "")
        self._scam_merge(d, found, in_message=True)
        scam = d["scam_risk"] in ("medium", "high")
        if not preview:
            self.event("attention", f"Message from {client}{' about ' + project if project else ''}: "
                                    f"{d['client_message'][:220]}", url=url)
            if scam:
                self.store.conv_set(url, scam=d["scam_risk"])
                warn = f"Possible scam in a message from {client}: {self._signals(d)}."
                self.event("attention", warn, url=url)
                if self.cfg.scam.get("alert", True):
                    self.tg.send(f"⚠️ {warn}\n{url}\nKeep the conversation and any payment on Workana, and don't open "
                                 "their links or files. BidPilot won't reply on its own here.")
        if not d.get("needs_reply"):
            if not preview:
                self.store.conv_set(url, last_client_hash=chash, client=client, project=project)
            return {"url": url, "action": "none", "why": "no reply needed"}

        lang = _code(d.get("client_language"))
        expected, lang_note, unsupported, new_override = pick_language(ar, lang, _code(d.get("requested_language")), override)
        needs_you, reason, notes = bool(d.get("needs_you")), d.get("needs_you_reason") or "", [lang_note] if lang_note else []
        if scam:
            needs_you, reason = True, f"Possible scam: {self._signals(d)}. Keep everything on Workana."
        if _code(d.get("reply_language")) != expected:
            d2 = self.llm.reply(text, proposal, my_name, LLM.language_rule(ar, force=expected, unsupported=unsupported))
            if _code(d2.get("reply_language")) == expected and d2.get("reply"):
                d["reply"], d["must_keep"] = d2["reply"], d2.get("must_keep") or []
                needs_you = needs_you or bool(d2.get("needs_you"))
                reason = reason or d2.get("needs_you_reason") or ""
            else:
                needs_you, reason = True, f"The reply isn't in {LANG_NAMES.get(expected, expected)}; check it."
        reply = (d.get("reply") or "").strip()
        original = reply
        if ar.get("humanize", True) and reply:
            reply, note = self.humanizer.humanize(reply, d.get("must_keep") or [], language=expected, min_chars=60)
            if note == "humanized":
                notes.append("Reworded by the humanizer.")
            elif note:
                notes.append(note[0].upper() + note[1:] + ".")
        problem = contact_problem(reply, self.cfg.profile)
        if problem:
            needs_you, reason = True, f"The reply would include {problem}, and Workana forbids sharing contact details."
        if not preview and not needs_you and \
                self.store.conv_count_today(url) >= int(ar.get("max_per_conversation_per_day", 3)):
            needs_you, reason = True, "Daily limit of automatic replies for this conversation reached."
        if scam:
            needs_you, reason = True, f"Possible scam: {self._signals(d)}. Keep everything on Workana."
        if preview:
            notes.insert(0, "Preview: typed into Workana to check the page, then removed. Nothing was sent."
                            + (f" Real reply would wait for you: {reason}" if needs_you and reason else ""))
        mode = ar.get("mode", "auto")
        status = "preview" if preview else "needs-you" if needs_you else "awaiting" if mode == "approve" else "scheduled"
        lo, hi = (ar.get("delay_minutes") or [2, 8])[:2]
        send_after = time.time() + 60 * random.uniform(float(lo), float(hi)) if status == "scheduled" else None
        if not preview:
            for old in last_open:
                self.store.reply_update(old["id"], status="cancelled", note="The client wrote again; replaced by a new reply.")
        rid = self.store.reply_add(conv_url=url, client=client, project=project, client_message=d["client_message"],
                                   client_hash=chash, client_language=lang, reply_language=expected, reply=reply,
                                   original_reply=original, status=status, send_after=send_after,
                                   note=" ".join(x for x in [reason if needs_you and not preview else "", *notes] if x))
        lname = LANG_NAMES.get(expected, expected)
        if preview:
            self.wk.fill_message(reply)
            self.wk.screenshot(f"reply-{rid}-preview")
            self.wk.fill_message("")  # leave the box empty: previews are never sent
            return {"url": url, "action": "preview", "id": rid, "language": expected, "reply": reply}
        self.store.conv_set(url, last_client_hash=chash, client=client, project=project)
        if new_override:
            self.store.conv_set(url, language_override=new_override)  # remembered for this conversation
        if status == "scheduled":
            self.event("info", f"Reply to {client} ready in {lname}; sending in about "
                               f"{max(1, round((send_after - time.time()) / 60))} min.", url=url)
            self.tg.send(f"💬 {client}: {d['client_message'][:400]}\n\n↩️ Replying in {lname} in a few minutes:\n{reply}")
        else:
            why = reason if needs_you else "waiting for your approval"
            self.event("attention", f"Reply to {client} needs you: {why}", url=url)
            self.tg.send(f"💬 {client}: {d['client_message'][:400]}\n\n🟡 Suggested reply ({lname}), {why}:\n{reply}",
                         buttons=[("Send", f"rsend:{rid}"), ("Skip", f"rskip:{rid}")])
        return {"url": url, "action": status, "id": rid, "language": expected, "reply": reply}

    def track_conversation(self, url, slugs, d, text, proj_title=""):
        """Results: a client wrote about one of your proposals (replied), or hired you."""
        now = datetime.now().isoformat(timespec="seconds")
        fields = {"slugs": json.dumps(slugs)}
        who = d.get("last_message_from")
        if who in ("client", "me"):
            fields.update(last_from=who, last_at=now)
        self.store.conv_set(url, **fields)
        if d.get("client_has_written") or who == "client":
            for slug in slugs:
                pid = self.store.set_outcome(slug, "replied")
                if pid:
                    self.event("success", f"A client answered your proposal: {self.store.get(pid)['title']}", pid, url)
        if d.get("hired"):
            pids = [self.store.set_outcome(slug, "hired") for slug in slugs]
            pid = next((x for x in pids if x), None) or next(
                (p["id"] for p in (self.store.by_slug(slug) for slug in slugs) if p and p.get("outcome") == "hired"), None)
            if not self.store.win_by_conv(url) and not (pid and self.store.win_by_pid(pid)):
                self.on_hired(pid, url, text, d)

    # ---------------- won projects ----------------
    def on_hired(self, pid=None, conv_url=None, thread_text="", d=None, platform=None, note=""):
        """You were hired: a plan with milestones and a checklist, deadline reminders, and a first message."""
        d = d or {}
        if (pid and self.store.win_by_pid(pid)) or (conv_url and self.store.win_by_conv(conv_url)):
            return None
        p = self.store.get(pid) if pid else None
        platform = platform or (p or {}).get("platform") or "workana"
        title = (p or {}).get("title") or d.get("project") or "A project"
        draft = {}
        if p and p.get("draft"):
            try:
                draft = json.loads(p["draft"])
            except ValueError:
                draft = {}
        proposal = f"Project: {title}\n\n{draft.get('proposal_text', '')}" if draft else None
        override = _code((self.store.conv_get(conv_url) or {}).get("language_override")) if conv_url else None
        plan = {}
        try:
            plan = self.llm.kickoff(thread_text, proposal, LLM.language_rule(self.cfg.auto_reply, override))
        except Exception as e:
            log.warning("Couldn't plan the kickoff: %s", e)
        today = date.today()
        days = plan.get("delivery_days") or draft.get("delivery_days") or int(self.cfg.wins.get("default_delivery_days") or 14)
        try:
            deadline = date.fromisoformat(plan.get("deadline") or "")
            if deadline < today:
                raise ValueError
        except ValueError:
            deadline = today + timedelta(days=int(days))
        milestones = [{"title": m.get("title", "")[:200], "done": False,
                       "due": min(deadline, today + timedelta(days=max(0, int(m.get("due_in_days") or 0)))).isoformat()}
                      for m in plan.get("milestones") or [] if m.get("title")]
        checklist = [{"text": str(t)[:300], "done": False} for t in plan.get("checklist") or [] if t]
        kickoff = (plan.get("kickoff_message") or "").strip()
        lang = _code(plan.get("language")) or "en"
        if kickoff and self.cfg.auto_reply.get("humanize", True):
            kickoff, _ = self.humanizer.humanize(kickoff, [], language=lang, min_chars=60)
        price = f"${draft['price_usd']:g}" if isinstance(draft.get("price_usd"), (int, float)) else ""
        url = (p or {}).get("url") or ""
        wid = self.store.win_add(pid=pid, platform=platform, title=title, client=d.get("client_name") or "", url=url,
                                 conv_url=conv_url or "", hired_at=datetime.now().isoformat(timespec="seconds"),
                                 deadline=deadline.isoformat(), price=price, milestones=milestones,
                                 checklist=checklist, notes=note, reminders=[], kickoff=kickoff)
        self.event("success", f"🎉 You were hired: {title}. Deadline {deadline.isoformat()}; plan in Won projects.",
                   pid, url or conv_url)
        msg = (f"🎉 You were hired: {title}\nDeadline: {deadline.strftime('%a %d %b')}"
               + (f" · {len(milestones)} milestones" if milestones else "") + (f"\n{note}" if note else ""))
        problem = contact_problem(kickoff, self.cfg.profile) if kickoff else None
        if kickoff and conv_url and platform == "workana":
            rid = self.store.reply_add(conv_url=conv_url, client=d.get("client_name") or "", project=title,
                                       client_message="", client_hash="", client_language="", reply_language=lang,
                                       reply=kickoff, original_reply=kickoff, status="needs-you", send_after=None,
                                       kind="kickoff",
                                       note="You were hired. Check this first message, then send it."
                                            + (f" It includes {problem}: edit it first." if problem else ""))
            self.tg.send(f"{msg}\n\nFirst message for the client ({lang_name(lang)}):\n{kickoff}",
                         buttons=[("Send", f"rsend:{rid}"), ("Skip", f"rskip:{rid}")])
        else:
            self.tg.send(msg + (f"\n\nSuggested first message:\n{kickoff}" if kickoff else ""))
        return wid

    def win_reminders(self, today=None):
        """Telegram reminders before deadlines and milestones of the projects you won."""
        today = today or date.today()
        before = sorted({max(0, int(x)) for x in self.cfg.wins.get("remind_days_before") or [3, 1]})
        out = []
        for w in self.store.wins("active"):
            sent, new = set(w.get("reminders") or []), []
            try:
                left = (date.fromisoformat(w.get("deadline") or "") - today).days
            except ValueError:
                left = None
            if left is not None and left < 0 and "overdue" not in sent:
                new.append(("overdue", f"⏰ {w['title']} is past its deadline ({w['deadline']})."))
            elif left is not None:
                due = [b for b in before if left <= b and f"deadline-{b}" not in sent]
                if due:
                    when = "today" if left == 0 else "tomorrow" if left == 1 else f"in {left} days"
                    new.append((f"deadline-{min(due)}", f"⏰ {w['title']} is due {when} ({w['deadline']})."))
                    new += [(f"deadline-{b}", None) for b in due if b != min(due)]
            for i, m in enumerate(w.get("milestones") or []):
                try:
                    mleft = (date.fromisoformat(m.get("due") or "") - today).days
                except ValueError:
                    continue
                if not m.get("done") and 0 <= mleft <= 1 and f"m{i}" not in sent:
                    new.append((f"m{i}", f"📌 {w['title']}: milestone “{m['title']}” is due "
                                         f"{'today' if mleft == 0 else 'tomorrow'}."))
            if new:
                for key, text in new:
                    if text:
                        self.event("attention", text, w.get("pid"), w.get("url") or w.get("conv_url"))
                        self.tg.send(text)
                        out.append(text)
                self.store.win_update(w["id"], reminders=sorted(sent | {k for k, _ in new}))
        return out

    # ---------------- morning summary ----------------
    def digest_text(self, now=None, extra=None):
        now = now or datetime.now()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        yday = today - timedelta(days=1)
        a, b = yday.isoformat(timespec="seconds"), today.isoformat(timespec="seconds")
        sent = self.store.sent_between(a, b)
        outcomes = self.store.outcomes_between(a, b)
        total = sum(sent.values())
        by_site = ", ".join(f"{NAMES.get(k, k)} {v}" for k, v in sorted(sent.items())) if len(sent) > 1 else ""
        lines = [f"☀️ BidPilot · {now.strftime('%a %d %b')}",
                 f"Yesterday: {total} proposal{'s' if total != 1 else ''} sent" + (f" ({by_site})" if by_site else "")
                 + f" · {outcomes['replied']} answered · {outcomes['hired']} hired"]
        waiting = len(self.store.awaiting())
        replies = len(self.store.replies("needs"))
        if waiting or replies:
            lines.append(f"Waiting for you: {waiting} proposal{'s' if waiting != 1 else ''} to review"
                         f" · {replies} message{'s' if replies != 1 else ''} to approve")
        for w in self.store.wins("active"):
            try:
                left = (date.fromisoformat(w.get("deadline") or "") - now.date()).days
            except ValueError:
                continue
            if left <= 3:
                when = "overdue" if left < 0 else "due today" if left == 0 else f"due in {left} day{'s' if left != 1 else ''}"
                done = sum(1 for c in w.get("checklist") or [] if c.get("done"))
                lines.append(f"Won: {w['title']} is {when} ({done}/{len(w.get('checklist') or [])} checklist done)")
        if self.cfg.connects.get("enabled", True):
            st = self.connect_state(now)
            lines.append(cx.describe(st, self.rules(st)))
            plan = self.plan() if self.cfg.autopilot.get("enabled", True) else None
            if plan and plan.get("summary"):
                lines.append("Plan: " + plan["summary"])
            ends = (st.get("plan_ends") or "") if st.get("known") else ""
            if ends and ends <= (now.date() + timedelta(days=7)).isoformat():
                lines.append(f"Your Workana plan renews or ends on {ends}: extra connects only last while a plan is active.")
        scams = self.store.scams_between(a, b)
        if scams:
            lines.append(f"Possible scams caught yesterday: {scams} (no connects spent on them)")
        for platform in ("workana", "freelancer", "freelas99"):
            pc = self.pacing(platform, now)
            if pc.get("enabled"):
                lines.append(f"Bids left on {NAMES[platform]}: {pc['left']}"
                             + (f" of {pc['total']}" if pc.get("total") else "")
                             + f" (renews {pc['renews']}) · about {pc['daily']} a day")
        reason = self.store.kv_get("pause_reason", "")
        lines.append("Status: " + (f"paused: {reason}" if reason else "paused" if self.paused else "running")
                     + f" · mode {self.cfg.mode}")
        lines += extra or []
        return "\n".join(lines)

    def send_digest(self, extra=None, force=False):
        dg = self.cfg.digest
        now = datetime.now()
        if not force:
            if not dg.get("enabled", True) or self.store.kv_get("digest_date") == now.date().isoformat():
                return False
            try:
                hh, mm = (int(x) for x in str(dg.get("time") or "08:30").split(":")[:2])
            except ValueError:
                hh, mm = 8, 30
            if (now.hour, now.minute) < (hh, mm):
                return False
        self.store.kv_set("digest_date", now.date().isoformat())
        if not self.tg.enabled:
            return False
        self.tg.send(self.digest_text(now, extra))
        return True

    # ---------------- warning signs ----------------
    def no_reply_check(self, now=None):
        """Alert when many proposals in a row got no answer at all (and optionally pause)."""
        sf = self.cfg.safety
        n = int(sf.get("no_reply_alert_after") or 0)
        if not n or self.cfg.auto_reply.get("mode", "auto") == "off":
            return None  # answers are only seen when BidPilot reads your Workana messages
        now = now or datetime.now()
        streak = self.store.no_reply_streak((now - timedelta(days=3)).isoformat(timespec="seconds"))
        alerted = int(self.store.kv_get("noreply_alerted", "0") or 0)
        if streak < n:
            if alerted:
                self.store.kv_set("noreply_alerted", 0)
            return None
        if streak < alerted + n:
            return None
        self.store.kv_set("noreply_alerted", streak)
        text = (f"No client has answered your last {streak} Workana proposals (sent 3+ days ago). Worth a look: "
                "your profile, prices, or the kind of projects you bid on.")
        self.event("attention", text)
        if sf.get("pause_on_no_replies"):
            self.pause(f"No answers to the last {streak} proposals",
                       "Look at your profile, prices and the projects you bid on, then press Start.")
            text += " BidPilot paused bidding; press Start to continue."
        self.tg.send("📉 " + text)
        return streak

    # ---------------- follow-ups ----------------
    def follow_up_cycle(self, limit=2):
        """One polite follow-up in Workana conversations where you wrote last and the client went quiet."""
        fu, ar = self.cfg.follow_ups, self.cfg.auto_reply
        mode = fu.get("mode", "off")
        if mode == "off":
            return []
        days = max(1, int(fu.get("after_days") or 3))
        before = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        out = []
        for c in self.store.followup_candidates(before, limit):
            url = c["url"]
            self.store.conv_set(url, followup_at=datetime.now().isoformat(timespec="seconds"))  # at most one, ever
            text, slugs = self.wk.read_thread(url)
            if any((self.store.by_slug(sl) or {}).get("outcome") == "hired" for sl in slugs) or self.store.win_by_conv(url):
                continue
            proj_title, proposal = self._proposal_for(slugs)
            override = _code(c.get("language_override")) or None
            d = self.llm.follow_up(text, proposal, LLM.language_rule(ar, override), days, ar.get("my_name", ""))
            client = c.get("client") or "the client"
            if not d.get("should_follow_up") or not (d.get("message") or "").strip():
                self.event("info", f"No follow-up for {client}: {d.get('reason') or 'not a good moment'}", url=url)
                continue
            lang = _code(d.get("language")) or "en"
            msg = d["message"].strip()
            if ar.get("humanize", True):
                msg, _ = self.humanizer.humanize(msg, [], language=lang, min_chars=60)
            problem = contact_problem(msg, self.cfg.profile)
            status = "awaiting" if mode == "approve" or problem else "scheduled"
            lo, hi = (ar.get("delay_minutes") or [2, 8])[:2]
            send_after = time.time() + 60 * random.uniform(float(lo), float(hi)) if status == "scheduled" else None
            note = f"Follow-up: no answer for {days}+ days." + (f" It includes {problem}: edit it first." if problem else "")
            rid = self.store.reply_add(conv_url=url, client=client, project=c.get("project") or proj_title,
                                       client_message="", client_hash="", client_language="", reply_language=lang,
                                       reply=msg, original_reply=d["message"].strip(), status=status,
                                       send_after=send_after, note=note, kind="followup")
            if status == "scheduled":
                self.event("info", f"Follow-up to {client} scheduled: {msg[:140]}", url=url)
            else:
                self.event("attention", f"Follow-up to {client} waits for your approval", url=url)
                self.tg.send(f"🔁 Follow-up for {client} (no answer for {days}+ days):\n{msg}",
                             buttons=[("Send", f"rsend:{rid}"), ("Skip", f"rskip:{rid}")])
            out.append(rid)
        return out

    def send_reply(self, rid, text=None, verify=True):
        """Send a reply (scheduled, or approved by you). Re-reads the conversation first."""
        r = self.store.reply_get(rid)
        if not r or r["status"] not in ("scheduled", "awaiting", "needs-you", "failed", "preview"):
            return False, "This reply isn't waiting to be sent."
        kind = r.get("kind") or "reply"
        ar = self.cfg.auto_reply
        if text is not None and text.strip():
            problem = contact_problem(text, self.cfg.profile)
            if problem and r["status"] == "scheduled":
                return False, f"Not sent: it includes {problem}."
            self.store.reply_update(rid, reply=text.strip())
            r["reply"] = text.strip()
        thread, _ = self.wk.read_thread(r["conv_url"])
        here = getattr(getattr(self.wk, "page", None), "url", "") or ""   # the message is only sent on this page
        if verify:
            st = self.llm.thread_state(thread, ar.get("my_name", ""))
            last = st.get("last_message_from")
            if kind == "followup" and last == "client":
                self.store.reply_update(rid, status="cancelled", note="The client wrote in the meantime.")
                self.store.conv_set(r["conv_url"], preview_hash="")
                return False, "The client wrote in the meantime, so the follow-up wasn't sent."
            if kind in ("reply", "kickoff") and last == "me":
                self.store.reply_update(rid, status="cancelled", note="You already wrote in Workana.")
                return False, "You already wrote in Workana, so this one wasn't sent."
            if kind == "reply" and last == "client" and not same_message(st.get("client_message"), r["client_message"]):
                self.store.reply_update(rid, status="cancelled", note="The client wrote again; a new reply will be drafted.")
                self.store.conv_set(r["conv_url"], preview_hash="")  # look at it again on the next check
                return False, "The client wrote again, so BidPilot drafts a new reply instead."
        keys = typist.plan(r["reply"], ar.get("typing_wpm", 70)) if ar.get("type_like_person", True) else None
        who = r.get("client") or "a client"
        self.on_busy(f"Typing a message to {who} (about {max(1, round(typist.seconds(keys)))} s)" if keys
                     else f"Sending a message to {who}")
        ok, msg = self.wk.send_message(r["reply"], bool(ar.get("send_with_enter")), keys=keys, expect=here)
        lname = LANG_NAMES.get(r["reply_language"], r["reply_language"])
        if ok:
            self.store.reply_update(rid, status="sent")  # keep the note (language, humanizer) as history
            self.store.conv_add_reply(r["conv_url"])
            self.store.conv_set(r["conv_url"], last_from="me", last_at=datetime.now().isoformat(timespec="seconds"))
            self.event("success", f"Replied to {r['client']} in {lname}: {r['reply'][:140]}", url=r["conv_url"])
            self.tg.send(f"✅ Replied to {r['client']} ({lname}):\n{r['reply']}")
        else:
            self.store.reply_update(rid, status="failed", note=msg)
            self.event("error", f"Couldn't send the reply to {r['client']}: {msg}", url=r["conv_url"])
            self.tg.send(f"⚠️ Reply to {r['client']} not sent: {msg}\n{r['conv_url']}")
        return ok, msg

    def send_due_replies(self):
        for r in self.store.replies_due(time.time()):
            if self.interrupted():
                return
            try:
                self.send_reply(r["id"])
            except NotLoggedIn:
                raise
            except WindowClosed:
                log.info("The window was closed before reply %s was typed; it's sent in a new window next round", r["id"])
                return
            except Exception as e:
                log.exception("Reply %s failed", r["id"])
                self.store.reply_update(r["id"], status="failed", note=str(e))
                self.event("error", f"Couldn't send a reply: {e}", url=r["conv_url"])

    def in_active_hours(self):
        start, end = self.cfg.lim("active_hours", [0, 24])
        return start <= datetime.now().hour < end


class Runner(threading.Thread):
    """Background worker. Every browser action happens on this thread."""

    def __init__(self, cfg_path, vault, store=None):
        super().__init__(name="bot-runner", daemon=True)
        self.cfg_path = cfg_path
        self.vault = vault
        self.store = store or Store()
        BRIDGE.paired = bool(self.store.kv_get("connector_token"))     # (whether a browser was ever connected)
        self.cmds = queue.Queue()
        self.jobs = collections.deque()
        self.lock = threading.RLock()
        self.shutdown_event = threading.Event()
        self.halt = threading.Event()          # "stop" pressed: interrupt long waits
        self.reload_needed = threading.Event()
        self.feed = None
        self.bot = None
        self.cfg = None
        self.error = ""
        self.busy = ""
        self.current = ""
        self.workana_login = "unknown"
        self.login_resume = False      # BidPilot was running when Workana asked to log in: it carries on once it can
        self._pw = None
        self._login_wk = None
        self.hold_window = False      # paused on a security check: BidPilot's window stays open for you to pass it
        self.check_reason = ""        # ...and that pause's reason: once you've passed the check, BidPilot carries on
        self.next_check_watch = 0.0
        self.browser_reason = ""      # paused because your browser was away: once it's back, BidPilot carries on
        self.resume_after = False     # ...and whether it was running before (a link you asked about while it was
                                      # stopped goes ahead, but BidPilot stays stopped)
        self.login_checks = {}        # connector code -> "ok", "needed", "check" or "error" (a login from your browser)
        self.next_search = 0.0
        self.next_inbox = time.time() + 20
        self.next_messages = time.time() + 60
        self.next_tg = 0.0
        self.next_house = time.time() + 15
        self.next_followups = time.time() + 300
        self.next_freelancer = time.time() + 30
        self.next_awards = time.time() + 120
        self.next_freelas99 = time.time() + 45
        self.next_survey = time.time() + 40
        self.errors_in_row = 0
        self.site_login = {}                    # site key -> "saved" / "needed", for sites other than Workana
        self._login_site = None
        self._load()
        self._requeue()

    def _restore_login(self, before):
        """Back to the Workana login BidPilot had before a login from your browser (none: no login)."""
        try:
            if self.bot:
                self.bot.close_browser(save=False)
        except Exception:
            log.debug("Closing the browser failed", exc_info=True)
        if before and before.get("cookies"):
            self.vault.save_session(before)
        else:
            self.vault.clear_session()

    def _requeue(self):
        """Jobs that were waiting when BidPilot last stopped go back in the queue."""
        since = (datetime.now() - timedelta(hours=24)).isoformat(timespec="seconds")
        for r in self.store.queued(since):
            self.jobs.append({"slug": r["slug"], "url": r["url"], "source": r.get("source") or "manual",
                              "text": r.get("feed_text"), "platform": r.get("platform") or "workana",
                              "queued_at": time.time()})

    # ---------- setup ----------
    def _playwright(self):
        if self._pw is None:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
        return self._pw

    def _load(self):
        old_browser = None
        if self.bot is not None:
            old_browser = self.bot._wk
        try:
            cfg = Config(self.cfg_path)
            cfg.apply_secrets(self.vault.secrets, strict=False)
            bot = Bot(cfg, self.vault, self.store, pw_provider=self._playwright)
            bot.enqueue = self.enqueue_job
            bot.on_pause_change = self._pause_changed
            bot.on_login_ok = self._login_ok
            bot.on_busy = self._set_busy
        except SystemExit as e:
            self.error = str(e)
            self.bot = None
            return
        if old_browser is not None:
            same = (self.cfg and self.cfg.headless == cfg.headless and self.cfg.channel == cfg.channel
                    and self.cfg.browser_where == cfg.browser_where)
            if same:
                bot._wk = old_browser
                old_browser.cfg = cfg
                old_browser.note = lambda text: bot.event("info", text)
                old_browser._saved_login = self.vault.load_session
            else:
                self.bot.close_browser()
        bot.interrupted = lambda: self.halt.is_set() or self.shutdown_event.is_set()
        self.cfg, self.bot, self.error = cfg, bot, ""
        if not cfg.api_key:
            self.error = "Add your Anthropic API key (Keys & security) so the bot can read and write proposals."

    # ---------- called from other threads ----------
    def command(self, *cmd):
        if cmd[0] == "stop":
            self.halt.set()
        self.cmds.put(cmd)

    def request_reload(self):
        self.reload_needed.set()

    def enqueue_job(self, job):
        """job: {slug, url, source, text?, force?, dry_run?, posted?}"""
        slug = job["slug"]
        existing = self.store.by_slug(slug)
        if existing and not job.get("force") and existing["status"] != "queued":
            return False
        with self.lock:
            if any(j["slug"] == slug for j in self.jobs):
                return False
            job.setdefault("queued_at", time.time())
            self.jobs.append(job)
        title = (job.get("data") or {}).get("title") or guess_title(job.get("text"), slug)
        pid = self.store.add(slug, job["url"], {"title": title}, "queued", job.get("source", "manual"),
                             job.get("text"))
        self.store.update(pid, platform=job.get("platform") or "workana")
        where = {"telegram": "Telegram", "search": "your Workana search", "manual": "you",
                 "freelancer": "Freelancer.com", "freelas99": "your 99Freelas search"}.get(job.get("source"), "")
        self.event("info", f"New job from {where}: {title}", pid, job["url"])
        return True

    def event(self, level, text, pid=None, url=None):
        self.store.add_event(level, text, pid, url)

    def is_running(self):
        return bool(self.bot) and not self.bot.paused

    def snapshot(self):
        with self.lock:
            queued = len(self.jobs)
        cfg = self.cfg
        return {
            "running": self.is_running(),
            "mode": cfg.mode if cfg else "",
            "busy": self.busy,
            "current": self.current,
            "error": self.error,
            "queued": queued,
            "workana_login": self.workana_login,
            "workana_session_saved": bool((self.vault.load_session() or {}).get("cookies")),
            "login_window_open": self._login_wk is not None,
            "active_hours": cfg.lim("active_hours", [0, 24]) if cfg else [0, 24],
            "in_active_hours": self.bot.in_active_hours() if self.bot else True,
            "cap": cfg.lim("max_bids_per_day", 10) if cfg else 0,
            "search_enabled": bool(cfg and cfg.search_enabled),
            "feed_enabled": bool(cfg and cfg.job_feed.get("enabled")),
            "pause_reason": self.store.kv_get("pause_reason", "") or "",
            "pause_help": self.store.kv_get("pause_help", "") or "",
            "check_window_open": self.hold_window,
            "pacing": [self.bot.pacing(k) for k in ("workana", "freelancer", "freelas99")] if self.bot else [],
            "platforms": {k: bool((cfg.platforms.get(k) or {}).get("enabled")) for k in ("workana", "freelancer", "freelas99")}
            if cfg else {},
            "site_login": dict(self.site_login),
            "login_site": self._login_site,
            "in_docker": IN_DOCKER,
            # where BidPilot opens Workana: its own window, or your browser through BidPilot Connector
            "browser_where": cfg.browser_where if cfg else "bidpilot",
            "browser_paired": bool(self.store.kv_get("connector_token")),
            "browser_connected": BRIDGE.connected(),
            "wins_active": len(self.store.wins("active")),
            **self._connects_view(),
        }

    def _connects_view(self):
        bot = self.bot
        if bot is None or not bot.cfg.connects.get("enabled", True):
            return {"connects": None, "plan": None}
        try:
            st = bot.connect_state()
            rules = bot.rules(st)
            plan = bot.plan() if bot.cfg.autopilot.get("enabled", True) else None
        except Exception as e:
            log.warning("Connects view failed: %s", e)
            return {"connects": None, "plan": None}
        return {"connects": {**st, "line": cx.describe(st, rules), "phase": cx.phase(st, rules), "rules": rules},
                "plan": plan}

    # ---------- the loop ----------
    def run(self):
        while not self.shutdown_event.is_set():
            try:
                self.step()
            except NotLoggedIn as e:
                self._guarded(self._login_needed, e)
            except AttentionNeeded as e:
                self._guarded(self._attention, e)
            except (Exception, SystemExit) as e:
                log.exception("Runner error")
                self.event("error", f"Unexpected error: {e}")
                self._count_error(e)
                time.sleep(5)
            time.sleep(0.5)
        self._close_all()

    def _guarded(self, fn, e):
        """Handling a pause must never stop the loop itself: then nothing would run until a restart."""
        try:
            fn(e)
        except Exception:
            log.exception("Couldn't handle %s", type(e).__name__)
            if self.bot is not None:
                try:
                    self.bot.set_paused(True)
                except Exception:
                    pass

    # ---------- warning signs ----------
    def _attention(self, e):
        """The site shows a security check or a warning: pause everything and say what to do."""
        bot = self.bot
        shot = None
        if bot is not None and bot._wk is not None:
            try:
                shot = bot.wk.screenshot("attention")
            except Exception:
                pass
        reason = e.detail
        self.resume_after = bot is not None and not bot.paused
        host = (e.url or "").split("://")[-1].split("/")[0].lower()
        site = next((x for x in SITES.values() if host.endswith(x.host)), WORKANA)
        if e.kind == "captcha":
            # The check is for BidPilot's own browser: passing it in your Chrome doesn't help, so it has to be
            # passed in BidPilot's window. A visible one stays open for that; with no window, the login one does.
            try:
                window = bot is not None and bot._wk is not None and not bot._wk.headless and bot._wk.state() == "ok"
            except Exception:
                window = False
            if window and getattr(bot._wk, "yours", False):
                self.hold_window = True
                self.check_reason = reason
                bot._wk.show()
                help_text = ("Click “Verify you are human” in the Workana tab BidPilot opened in your browser (it's now "
                             "in front). BidPilot carries on by itself once it's passed.")
            elif window:
                self.hold_window = True
                self.check_reason = reason
                help_text = ("Click “Verify you are human” in BidPilot's browser window (it stays open for this). "
                             "BidPilot carries on by itself once it's passed.")
            elif bot is not None and self.cfg and self.cfg.browser_where == "yours":
                help_text = ("Workana showed a security check in your browser. Open Workana there and pass it, then "
                             "press Start.")
            elif site.key == "workana":
                help_text = ("Go to Job sources → Workana login and click Log in again. In the window that opens, go "
                             "to your Workana inbox and pass the check, click “I've logged in”, then press Start.")
            else:
                help_text = (f"Log in to {site.name} again from Job sources. Pass the check in the window that opens, "
                             "click “I've logged in”, then press Start.")
        elif e.kind == "browser":
            self.browser_reason = reason
            if self.store.kv_get("connector_token"):
                help_text = ("Open your browser (BidPilot Connector connects by itself within half a minute), or wake "
                             "your computer. BidPilot carries on by itself when your browser is back.")
            else:
                help_text = ("Open BidPilot in the browser where you're logged in to Workana, with BidPilot Connector "
                             "added (README, BidPilot Connector): it connects by itself, and BidPilot carries on.")
        else:
            help_text = f"Open {site.name} in your browser and read it. When everything is fine, press Start."
        if bot is not None:
            bot.pause(reason, help_text)
            bot.tg.send(f"⛔ BidPilot paused: {reason}.\n{help_text} (Or send /resume when it's done.)\n{e.url}",
                        photo=shot)
        self.event("error", f"Paused: {reason}. {help_text}", url=e.url)

    def _watch_check(self, bot):
        """Paused on a security check, with BidPilot's window open for you: once you've passed it there, carry on
        (the project it stopped on goes first). True when it did."""
        now = time.time()
        if now < self.next_check_watch or bot._wk is None or not bot.paused:
            return False
        self.next_check_watch = now + 3
        if not self.check_reason or self.store.kv_get("pause_reason") != self.check_reason:
            return False                   # paused for something else since then: that waits for Start
        wk = bot._wk
        try:
            if wk.state() != "ok" or not wk.page.url.startswith("http"):
                return False               # window closed: Start opens it again
            if wk.page_check(unreadable=("unknown", "")):
                return False               # still the check (or now a warning, which needs you)
        except Exception:
            return False
        bot.save_session()                 # what passing it gave BidPilot's browser stays with your login
        self.hold_window, self.check_reason = False, ""
        self._carry_on(bot)
        self.event("success", "Security check passed. BidPilot carries on.")
        try:
            bot.tg.send("✅ Security check passed. BidPilot carries on.")
        except Exception:
            pass
        return True

    def _carry_on(self, bot):
        """After a pause that cleared by itself: the project it stopped on goes first. BidPilot runs again if it was
        running; if you had stopped it (and asked about one link), it stays stopped and only that link goes ahead."""
        with self.lock:
            for j in self.jobs:
                j.pop("held", None)
        if self.resume_after:
            bot.set_paused(False)
        else:
            self.store.kv_set("pause_reason", "")
            self.store.kv_set("pause_help", "")

    def _watch_browser(self, bot):
        """Paused because your browser was away: once BidPilot Connector checks in again, carry on."""
        if not bot.paused or self.store.kv_get("pause_reason") != self.browser_reason:
            self.browser_reason = "" if not bot.paused else self.browser_reason
            return False
        if not BRIDGE.connected():
            return False
        self.browser_reason = ""
        self._carry_on(bot)
        self.event("success", "Your browser is back. BidPilot carries on.")
        try:
            bot.tg.send("✅ Your browser is back. BidPilot carries on.")
        except Exception:
            pass
        return True

    def _count_error(self, e):
        self.errors_in_row += 1
        bot = self.bot
        if bot is None:
            return
        sf = bot.cfg.safety
        limit = int(sf.get("max_errors_in_row") or 0)
        if sf.get("auto_pause", True) and limit and self.errors_in_row >= limit and not bot.paused:
            reason = f"{self.errors_in_row} errors in a row (last: {str(e)[:160]})"
            bot.pause(reason, "Check the Log page, then press Start.")
            self.event("error", f"Paused after {reason}. Check the Log, then press Start.")
            bot.tg.send(f"⛔ BidPilot paused after {reason}. Check the Log page, then press Start.")
            self.errors_in_row = 0

    def _housekeeping(self, bot):
        """Things that don't need the browser and run even while paused."""
        try:
            extra = []
            if self.feed and bot.cfg.job_feed.get("enabled"):
                st = self.feed.snapshot().get("state")
                extra.append("Job feed: " + ("listening" if st == "listening" else f"not listening ({st})"))
            bot.send_digest(extra)
            bot.win_reminders()
            bot.no_reply_check()
        except Exception as e:
            log.warning("Housekeeping failed: %s", e)
        failed = float(self.store.kv_get("plan_failed_at", "0") or 0)
        if time.time() - failed > 3600:   # after a failure (bad key, network), wait an hour before trying again
            try:
                bot.make_plan()
            except Exception as e:
                self.store.kv_set("plan_failed_at", time.time())
                log.warning("Couldn't make the connects plan: %s", e)
        fc = bot.cfg.platforms.get("freelancer") or {}
        if fc.get("enabled") and bot.cfg.freelancer_token and time.time() >= self.next_awards:
            self.next_awards = time.time() + 1800
            try:
                bot.freelancer_awards()
            except Exception as e:
                log.warning("Freelancer.com award check failed: %s", e)

    def step(self):
        self._process_commands()
        if self.reload_needed.is_set():
            self.reload_needed.clear()
            self._load()
        bot = self.bot
        if bot is None:
            return
        now = time.time()
        if now >= self.next_tg:
            self.next_tg = now + 10
            bot.poll_telegram()
        if now >= self.next_house:
            self.next_house = now + 300
            self._housekeeping(bot)
        manual = self._next_job(manual_only=True)
        if manual:
            return self._do_job(manual)
        if not self.is_running() or self.error:
            if self.hold_window and not self.error and self._watch_check(bot):
                return                           # passed: the next round carries on, in the same window
            if self.browser_reason and not self.error and self._watch_browser(bot):
                return
            if bot._wk is not None and self._login_wk is None and not self.hold_window:
                bot.close_browser()
            self.busy = ""
            return
        self.hold_window = False                 # running again: the window is BidPilot's own once more
        if not bot.in_active_hours():
            self.busy = "Outside active hours"
            return
        ar = bot.cfg.auto_reply
        if ar.get("mode", "auto") != "off":
            if self.store.replies_due(now):
                self.busy = "Sending a reply to a client"
                try:
                    bot.send_due_replies()
                finally:
                    self.busy = ""
                return
            if now >= self.next_inbox:
                self.busy = "Checking client messages"
                self.next_inbox = time.time() + 60 * float(ar.get("check_minutes", 5) or 5) * random.uniform(0.85, 1.15)
                try:
                    bot.reply_cycle()
                    if bot.reply_backlog:
                        self.next_inbox = time.time() + 60
                finally:
                    self.busy = ""
                return
            if bot.cfg.follow_ups.get("mode", "off") != "off" and now >= self.next_followups:
                self.next_followups = time.time() + 1800
                self.busy = "Looking for conversations to follow up"
                try:
                    bot.follow_up_cycle()
                finally:
                    self.busy = ""
                return
        job = self._next_job()
        if job:
            return self._do_job(job)
        plats = bot.cfg.platforms
        cc = bot.cfg.connects
        if cc.get("enabled", True) and cc.get("read_from_workana", True) and (plats.get("workana") or {}).get("enabled", True) \
                and now >= self.next_survey:
            self.next_survey = time.time() + 3600 * max(1.0, float(cc.get("read_every_hours") or 6))
            self.busy = "Reading your connects on Workana"
            try:
                bot.survey_account()
            finally:
                self.busy = ""
            return
        if bot.cfg.search_enabled and bot.cfg.search_urls and (plats.get("workana") or {}).get("enabled", True) \
                and now >= self.next_search:
            self.busy = "Checking your Workana searches"
            self.next_search = time.time() + 60 * bot.cfg.lim("poll_minutes", 20) * random.uniform(0.8, 1.2)
            try:
                for slug, url in bot.search_new():
                    self.enqueue_job({"slug": slug, "url": url, "source": "search"})
            finally:
                self.busy = ""
            return
        fc = plats.get("freelancer") or {}
        if fc.get("enabled") and bot.cfg.freelancer_token and now >= self.next_freelancer:
            self.busy = "Checking Freelancer.com"
            self.next_freelancer = time.time() + 60 * max(5, float(fc.get("check_minutes") or 10)) * random.uniform(0.9, 1.1)
            try:
                for p in bot.freelancer_new():
                    self.enqueue_job({"slug": p["slug"], "url": p["url"], "source": "freelancer",
                                      "platform": "freelancer", "data": p, "posted": p.get("posted")})
                self.errors_in_row = 0
            except FreelancerError as e:
                self.event("error", f"Freelancer.com: {e}")
                self._count_error(e)
            finally:
                self.busy = ""
            return
        nf = plats.get("freelas99") or {}
        if nf.get("enabled") and nf.get("search_urls") and now >= self.next_freelas99:
            self.busy = "Checking your 99Freelas searches"
            self.next_freelas99 = time.time() + 60 * max(5, float(nf.get("check_minutes") or 20)) * random.uniform(0.85, 1.15)
            try:
                for slug, url in bot.search_new(nf["search_urls"], FREELAS99):
                    self.enqueue_job({"slug": slug, "url": url, "source": "freelas99", "platform": "freelas99"})
            except NotLoggedIn:
                self.site_login["freelas99"] = "needed"
                self.event("error", "99Freelas asked to log in. Log in from Sources; Workana keeps working.")
                self.next_freelas99 = time.time() + 3600
            finally:
                self.busy = ""
            return
        if now >= self.next_messages:
            self.busy = "Checking Workana messages"
            bot.check_messages()
            bot.save_session()
            self.next_messages = time.time() + 60 * bot.cfg.lim("poll_minutes", 20)
        if bot._wk is not None and getattr(bot._wk, "yours", False):
            bot._wk.done()                       # your browser: BidPilot's tab closes between jobs
        self.busy = "Waiting for new jobs"

    def _next_job(self, manual_only=False):
        with self.lock:
            for i, j in enumerate(self.jobs):
                if not manual_only or (j.get("source") == "manual" and not j.get("held")):
                    del self.jobs[i]
                    return j
        return None

    def _do_job(self, job):
        slug, url = job["slug"], job["url"]
        platform = job.get("platform") or "workana"
        row = self.store.by_slug(slug)
        if row and row["status"] != "queued" and not job.get("force"):
            return
        plat = (self.cfg.platforms.get(platform) or {}) if self.cfg else {}
        if row and not plat.get("enabled", platform == "workana") and job.get("source") != "manual":
            self.store.update(row["id"], status="skipped", note=f"{NAMES.get(platform, platform)} is off in Sources.")
            return
        hours = float(self.cfg.job_feed.get("catch_up_hours", 3) or 0)
        posted = job.get("posted")
        if job.get("source") == "telegram" and hours and posted:
            try:
                age = datetime.now(timezone.utc) - datetime.fromisoformat(posted)
                if age > timedelta(hours=hours):
                    self.store.update(row["id"], status="skipped", note=f"Too old (posted {int(age.total_seconds() // 3600)} h ago).")
                    return
            except ValueError:
                pass
        self.busy = f"Checking: {(row or {}).get('title') or slug}"
        self.current = slug
        try:
            self.bot.handle_project(slug, url, source=job.get("source", "manual"), feed_text=job.get("text"),
                                    dry_run=job.get("dry_run", False), platform=platform, data=job.get("data"),
                                    posted=job.get("posted"), write=job.get("write", False))
            after = self.store.by_slug(slug) or {}
            if after.get("status") in ("dry-run", "awaiting", "submitted") and platform == "workana":
                self.workana_login = "ok"  # the proposal form opened, so the login works
            self.errors_in_row = 0
        except NotLoggedIn:
            if platform != "workana":   # another site's login doesn't stop Workana
                self.site_login[platform] = "needed"
                if row:
                    self.store.update(row["id"], status="error",
                                      note=f"{NAMES.get(platform, platform)} asked to log in. Log in from Sources, "
                                           "then press Check again.")
                self.event("error", f"{NAMES.get(platform, platform)} asked to log in. Log in from Sources.",
                           row and row["id"], url)
                return
            with self.lock:
                # it waits until you're logged in: a link you asked about would otherwise be tried again and again
                self.jobs.appendleft({**job, "held": True})
            raise
        except AttentionNeeded:
            with self.lock:
                # it waits for Start: links you check by hand run even while paused, and retrying this one would
                # hit the same check again and again (and pull the window away while you pass it)
                self.jobs.appendleft({**job, "held": True})
            raise
        except (Exception, SystemExit) as e:
            log.exception("Project %s failed", url)
            if row:
                self.store.update(row["id"], status="error", note=str(e))
            self.event("error", f"Error on {url}: {e}", row and row["id"], url)
            self._count_error(e)
        finally:
            self.busy = ""
            self.current = ""

    def _login_needed(self, e=None):
        running = self.bot is not None and not self.bot.paused
        self.login_resume = running or (self.login_resume and self.workana_login == "needed")
        self.workana_login = "needed"
        if self.bot and not self.bot.paused:
            self.bot.set_paused(True)
        how = ("log in to Workana in your browser (BidPilot works there). BidPilot checks it again when you press "
               "Start or connect a browser"
               if self.cfg and self.cfg.browser_where == "yours" else
               "log in on your computer and copy session.enc into the data folder (see README, Docker)"
               if IN_DOCKER else "log in from the dashboard (or python -m bot login)")
        self.event("error", f"Workana login needed: {how}. The bot is paused until then.")
        if self.bot:
            self.bot.tg.send("⛔ Workana asked to log in. The bot is paused until you log in again"
                             + (": log in to Workana in your browser, then press Start (or send /resume)."
                                if self.cfg and self.cfg.browser_where == "yours" else "."))

    def _login_ok(self):
        self.workana_login = "ok"

    def _set_busy(self, label):
        self.busy = label

    def _pause_changed(self, paused):
        """BidPilot runs again (Start, /resume, or a pause that cleared by itself): if Workana asked to log in, it
        first checks the login in your browser."""
        if not paused and self.workana_login == "needed" and self.cfg and self.cfg.browser_where == "yours":
            self.cmds.put(("probe_login",))

    def _probe_login(self):
        """Is Workana logged in, in your browser? BidPilot opens your Workana inbox in a background tab there. It runs
        when you connect a browser, and before BidPilot carries on after Workana asked to log in."""
        bot = self.bot
        if bot is None or not self.cfg or self.cfg.browser_where != "yours":
            return
        self.busy = "Checking the Workana login in your browser"
        try:
            ok = bot.wk.is_logged_in(self.cfg.inbox_url)
        except BrowserAway:
            return                     # your browser isn't there: BidPilot checks when it is
        finally:
            self.busy = ""
            try:
                if bot._wk is not None and getattr(bot._wk, "yours", False):
                    bot._wk.done()     # (its tab closes)
            except Exception:
                pass
        if not ok:
            self._login_needed()
            return
        was, self.workana_login = self.workana_login, "ok"
        if was != "needed":
            return
        go_on = self.login_resume and bot.paused and not self.store.kv_get("pause_reason")
        self.login_resume = False
        if go_on:
            bot.set_paused(False)
        text = "Workana is logged in, in your browser." + (" BidPilot carries on." if go_on else "")
        self.event("success", text)
        try:
            bot.tg.send("✅ " + text)
        except Exception:
            pass

    def _process_commands(self):
        while True:
            try:
                cmd = self.cmds.get_nowait()
            except queue.Empty:
                return
            name = cmd[0]
            try:
                if name == "start":
                    self.halt.clear()
                    if self.feed and self.cfg and self.cfg.job_feed.get("enabled") and \
                            self.feed.snapshot().get("state") != "listening":
                        self.feed.restart()  # retry the job feed, e.g. after connecting Telegram
                    if self.bot:
                        self.bot.set_paused(False)
                        self.next_messages = min(self.next_messages, time.time() + 30)
                        self.event("info", "Bot started.")
                elif name == "stop":
                    self.halt.clear()
                    self.login_resume = False
                    if self.bot:
                        self.bot.set_paused(True)
                        self.event("info", "Bot stopped.")
                elif name == "probe_login":
                    self._probe_login()
                elif name == "check_now":
                    self.next_search = 0
                    self.next_messages = 0
                    self.next_freelancer = 0
                    self.next_freelas99 = 0
                    if self.feed:
                        self.feed.restart()
                elif name == "mark_hired":
                    p = self.store.get(cmd[1])
                    if p and self.bot and not self.store.win_by_pid(p["id"]):
                        self.busy = "Planning the project you won"
                        try:
                            self.store.set_outcome(p["slug"], "hired")
                            conv = self.store.conversation_for_slug(p["slug"])
                            thread = ""
                            if conv and (p.get("platform") or "workana") == "workana":
                                try:
                                    thread, _ = self.bot.wk.read_thread(conv)
                                except NotLoggedIn:
                                    raise
                                except Exception as e:
                                    log.warning("Couldn't read the conversation: %s", e)
                            self.bot.on_hired(p["id"], conv, thread, {"project": p.get("title")})
                        finally:
                            self.busy = ""
                elif name == "survey_now":
                    if self.bot:
                        self.busy = "Reading your connects on Workana"
                        try:
                            got = self.bot.survey_account()
                            if got:
                                self.event("success", "Connects read from Workana.")
                        finally:
                            self.busy = ""
                elif name == "profile_import":
                    if self.bot:
                        self.busy = "Reading your Workana profile"
                        status = {"state": "done"}
                        try:
                            self.bot.import_workana_profile(cmd[1] if len(cmd) > 1 else "")
                        except NotLoggedIn:
                            status = {"state": "error", "error": "Workana asked to log in. Log in again from Job "
                                                                 "sources, then try again."}
                            raise
                        except AttentionNeeded:
                            status = {"state": "error", "error": "Workana showed a security check. Pass it (see "
                                                                 "Today), then try again."}
                            raise
                        except Exception as e:
                            log.warning("Profile import failed: %s", e)
                            status = {"state": "error", "error": str(e)[:300]}
                            self.event("error", f"Couldn't read your Workana profile: {str(e)[:200]}")
                        finally:
                            self.busy = ""
                            self.store.kv_set("profile_import", json.dumps(status))
                elif name == "login_check":
                    # your browser's Workana login (from BidPilot Connector): BidPilot tries it in its own browser.
                    # Done here, between jobs, so a job's browser can't save over it. If Workana doesn't take it,
                    # BidPilot goes back to the login it had, so a failed try changes nothing.
                    code = cmd[1] if len(cmd) > 1 else ""
                    cookies = cmd[2] if len(cmd) > 2 else []
                    before, replaced, result = None, False, "error"
                    try:
                        if self.bot:
                            self.busy = "Checking the Workana login from your browser"
                            self.hold_window = False
                            self.bot.close_browser(save=True)    # BidPilot's own login, as it is right now
                            before = self.vault.load_session()
                            self.vault.save_session(with_browser_login(before, cookies))
                            replaced = True
                            ok = self.bot.wk.is_logged_in(self.cfg.inbox_url)
                            result = "ok" if ok else "needed"
                            if ok:
                                self.workana_login = "ok"
                                self.bot.save_session()
                                self.event("success", "Workana login from your browser saved (encrypted).")
                            else:
                                self.event("error", "Workana didn't accept the login from your browser, so BidPilot "
                                                    "kept the login it had. Log in to Workana in your browser and send "
                                                    "it again, or log in in BidPilot's window.")
                    except AttentionNeeded:
                        result = "check"     # the new login stays: it may work once you pass the check
                        raise
                    finally:
                        self.busy = ""
                        if replaced and result not in ("ok", "check"):
                            self._restore_login(before)
                        self.login_checks[code] = result
                elif name == "plan_now":
                    if self.bot:
                        self.busy = "Planning how to use your connects"
                        try:
                            if self.bot.make_plan(force=True):
                                self.event("success", "New connects plan ready.")
                        finally:
                            self.busy = ""
                elif name == "digest_now":
                    if self.bot:
                        if self.bot.tg.enabled:
                            self.bot.send_digest(force=True)
                            self.event("info", "Morning summary sent to Telegram.")
                        else:
                            self.event("warn", "Connect a Telegram alert bot (Settings, Alerts) to get the summary.")
                elif name == "approve":
                    self.halt.clear()
                    pid, values = cmd[1], cmd[2]
                    self.busy = "Sending a proposal"
                    try:
                        ok, _ = self.bot.approve(pid, values)
                        if ok:
                            self.workana_login = "ok"
                    finally:
                        self.busy = ""
                elif name == "reply_send":
                    rid, text = cmd[1], cmd[2]
                    self.busy = "Sending a reply to a client"
                    try:
                        ok, msg = self.bot.send_reply(rid, text)
                        if not ok:
                            self.event("warn", msg)
                    finally:
                        self.busy = ""
                elif name == "reply_preview":
                    self.busy = "Previewing replies (nothing is sent)"
                    try:
                        res = self.bot.reply_cycle(preview=True, limit=cmd[1] if len(cmd) > 1 else 3)
                        n = sum(1 for x in res if x.get("action") == "preview")
                        self.event("info", f"Previewed replies for {n} conversation(s). Nothing was sent.")
                    finally:
                        self.busy = ""
                elif name == "reply_check_now":
                    self.next_inbox = 0
                elif name == "login_start":
                    self._login_start(cmd[1] if len(cmd) > 1 else "workana")
                elif name == "login_done":
                    self._login_done()
                elif name == "workana_logout":
                    if self.bot:
                        self.bot.close_browser()
                    self.vault.clear_session()
                    self.workana_login = "needed"
                    self.event("info", "Logged out of Workana (saved login deleted).")
            except NotLoggedIn as e:
                self._login_needed(e)
            except AttentionNeeded as e:
                self._attention(e)
            except (Exception, SystemExit) as e:
                log.exception("Command %s failed", name)
                self.event("error", f"{name} failed: {e}")

    # ---------- Workana login in a visible window ----------
    def _login_start(self, site_key="workana"):
        if self._login_wk is not None:
            return
        if IN_DOCKER:
            self.event("error", "Docker has no screen for a login window. Log in on your computer "
                                "(python -m bot ui), then copy vault.json and session.enc into the data folder.")
            return
        site = SITES.get(site_key, WORKANA)
        self.hold_window = False
        if self.bot:
            self.bot.close_browser()
        self._login_wk = Workana(self.cfg, self.vault.load_session(), pw=self._playwright(), headless=False)
        self._login_site = site.key
        self._login_wk.page.goto(site.login_url)
        self.event("info", f"A browser window opened: log in to {site.name} there, then click “I've logged in”.")

    def _login_done(self):
        if self._login_wk is None:
            return
        site = SITES.get(self._login_site or "workana", WORKANA)
        ok = keep = False
        try:
            state = self._login_wk.session_state()   # one saved session holds the cookies of every site
            self.vault.save_session(state)
            if site.key == "workana":
                try:
                    ok = self._login_wk.is_logged_in(self.cfg.inbox_url)
                except AttentionNeeded:
                    keep = True                       # the window stays open so you can pass the check in it
                    self.event("warn", "Workana is showing a security check in the login window. Pass it there "
                                       "(you should end up on your inbox), then click “I've logged in” again.")
                    return
                if ok:
                    self.vault.save_session(self._login_wk.session_state())
            else:
                ok = True
        finally:
            if not keep:
                self._login_wk.close()
                self._login_wk = None
                self._login_site = None
        if site.key == "workana":
            self.workana_login = "ok" if ok else "needed"
            self.event("success" if ok else "error",
                       "Workana login saved (encrypted)." if ok else "Workana still shows the login page. Try again.")
        else:
            self.site_login[site.key] = "saved"
            self.event("success", f"{site.name} login saved (encrypted).")

    def _close_all(self):
        if self.bot:
            self.bot.close_browser()
        if self._login_wk:
            self._login_wk.close()
            self._login_wk = None
        if self._pw:
            self._pw.stop()
            self._pw = None

    def shutdown(self):
        self.shutdown_event.set()
        self.halt.set()

    # ---------- one-off run (CLI "once") ----------
    def run_once(self):
        if self.feed:
            self.feed.poll_now()
        if self.cfg.search_enabled:
            for slug, url in self.bot.search_new():
                self.enqueue_job({"slug": slug, "url": url, "source": "search"})
        fc = self.cfg.platforms.get("freelancer") or {}
        if fc.get("enabled") and self.cfg.freelancer_token:
            for p in self.bot.freelancer_new():
                self.enqueue_job({"slug": p["slug"], "url": p["url"], "source": "freelancer",
                                  "platform": "freelancer", "data": p, "posted": p.get("posted")})
        while True:
            job = self._next_job()
            if not job:
                break
            self._do_job(job)
        self.bot.check_messages()
        self._close_all()


def start_feed(runner):
    """Connect the Telegram job feed to the runner (jobs go into the runner's queue)."""
    from .feed import FeedService
    feed = FeedService(runner.vault, runner.store, lambda: runner.cfg.job_feed if runner.cfg else {},
                       runner.enqueue_job, runner.event)
    runner.feed = feed
    if runner.cfg and runner.cfg.job_feed.get("enabled"):
        feed.restart()
    return feed


def instance_lock(port=47831):
    """Only one copy of the bot may use the browser and the Workana login at a time."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
    except OSError:
        raise SystemExit("BidPilot is already running (another terminal or the web interface). Stop it first.")
    return s


class RingLog(logging.Handler):
    """Keeps the last log lines for the Logs page."""

    def __init__(self, size=500):
        super().__init__()
        self.lines = collections.deque(maxlen=size)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))

    def emit(self, record):
        try:
            self.lines.append(self.format(record))
        except Exception:
            pass

