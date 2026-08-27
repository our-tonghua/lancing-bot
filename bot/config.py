import copy
import os
import shutil
import threading
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent          # the program
DATA = Path(os.environ.get("BIDPILOT_DATA") or ROOT)    # your files (vault, settings, history); a volume in Docker
IN_DOCKER = os.environ.get("BIDPILOT_DOCKER") == "1"

# Thinking effort for Claude: off (answers without thinking first, where the model allows it; models that always
# think stay at their own default) | low | medium | high | xhigh | max (Anthropic's effort levels)
EFFORTS = ("off", "low", "medium", "high", "xhigh", "max")

DEFAULTS = {
    "settings_version": 2,
    # match: checking projects and messages (every project, so a fast model) | write: proposals, replies, profile
    "anthropic": {"match_model": "claude-haiku-5-5", "write_model": "claude-sonnet-5-5",
                  "match_effort": "off", "write_effort": "off"},
    # How Claude writes proposals and replies. HumanizeAI.pro's API takes only the text, so tone, writing level,
    # length and your own style are set here, for Claude (see bot/style.py)
    "writing_style": {"tone": "standard", "level": "default", "length": "auto", "custom": False, "samples": ""},
    # Your prompts for writing proposals ("bid") and replies to clients ("reply"); empty: BidPilot's own (shown in
    # Settings, Prompts). BidPilot always adds the rules it needs (facts only from your profile, the form, Workana's
    # rules, the scam check), whatever a prompt says
    "prompts": {"bid": "", "reply": ""},
    "profile_file": "profile.md",
    "job_feed": {
        "enabled": True,
        "source": "https://t.me/+aLgjHsvGQDo5ODVh",
        "check_seconds": 30,
        "catch_up_hours": 3,
        "prescreen": True,
        "follow_link_domains": [],
    },
    "search_enabled": False,
    "search_urls": [],
    # A project scoring at least min_score always gets a proposal; a check that flags it (red flags, client, budget,
    # bids, connects plan) holds the draft for you ("hold") or skips it ("skip")
    # safety_level: a project's proposal goes out by itself only if its safety score is at least this (0: every
    # match; 100: only projects with nothing found). Safety score: 100 minus safety_points for each red flag (by how
    # serious Claude rates it) and for each client check the client fails. Scam signs: Scam protection, below
    "filters": {"min_score": 70, "min_budget_usd": 50, "max_existing_bids": 40,
                "languages": ["en", "es", "pt"], "exclude_keywords": [], "on_fail": "hold", "safety_level": 70,
                "safety_points": {"minor": 5, "moderate": 15, "serious": 35, "client": 15}},
    "mode": "dry-run",
    "limits": {"max_bids_per_day": 10, "max_new_projects_per_cycle": 15, "min_delay_seconds": 90,
               "max_delay_seconds": 300, "poll_minutes": 20, "active_hours": [8, 23]},
    "notify": {"telegram_chat_id": "", "check_workana_inbox": True, "inbox_url": "https://www.workana.com/inbox"},
    "email": {"enabled": False, "imap_host": "imap.gmail.com", "username": "", "from_contains": "workana"},
    # service: auto (a HumanizeAI.pro key, hai_..., needs nothing else) | humanizeai_pro | custom (the fields below)
    "humanizer": {"enabled": False, "service": "auto", "url": "", "auth_header": "Authorization", "auth_prefix": "Bearer ",
                  "text_field": "text", "extra_body": {}, "output_path": "output", "min_chars": 150, "wait_seconds": 150},
    "auto_reply": {
        "mode": "auto",                    # off | approve | auto
        "my_languages": ["pt", "en"],      # languages you write in
        "reply_language": "match",         # match: the client's language if it's one of yours | fixed: always main
        "main_language": "en",             # fallback (match) or the only reply language (fixed)
        "client_requests": "mine",         # client asks for a language -> mine: switch only to your languages | any
        "humanize": True,                  # reword replies with the humanizer (if it's set up)
        "check_minutes": 5,                # how often to look for new client messages
        "delay_minutes": [2, 8],           # random wait before an automatic reply
        "max_per_conversation_per_day": 3, # stops endless back-and-forth (e.g. with an auto-responder)
        "my_name": "",                     # your name as Workana shows it, to tell your messages apart
        "conversation_link_pattern": r"/(?:inbox|messages)/(?!bid/)[^/?#]+",
        "send_with_enter": False,          # press Enter if no Send button is found
        "type_like_person": True,          # type each message into the chat a few letters at a time, not at once
        "typing_wpm": 70,                  # ...at this speed (words a minute: about 70 is a quick typist)
    },
    "client_check": {"enabled": True, "min_rating": 4.0, "require_payment_verified": False,
                     "skip_new_clients": False, "min_hire_rate": 0},
    "quality_check": {"enabled": True, "min_score": 75},
    "duplicate_check": {"enabled": True, "threshold": 0.5, "days": 30},
    "pricing": {"hourly_rate_usd": 0, "min_project_usd": 0, "strategy": "auto"},
    "portfolio": {"include_links": False},
    "learning": {"use_examples": True},
    "bid_budget": {"enabled": False, "monthly_bids": 0, "renews_on_day": 1, "reserve_percent": 20,
                   "reserve_min_score": 85, "platforms": ["freelancer"]},
    "connects": {"enabled": True, "read_from_workana": True, "read_every_hours": 6,
                 "pages": ["https://www.workana.com/dashboard", "https://www.workana.com/jobs",
                           "https://www.workana.com/plans"],
                 "leftover_hours": 36, "leftover_min_score": 55, "max_bids_low_match": 15,
                 "extra_min_score": 85, "extra_per_week": 15, "extra_keep": 20},
    "autopilot": {"enabled": True, "floor_score": 50, "every_hours": 24},
    "scam": {"likely": "hold", "possible": "hold", "alert": True},
    "digest": {"enabled": True, "time": "08:30"},
    "follow_ups": {"mode": "off", "after_days": 3},
    "wins": {"default_delivery_days": 14, "remind_days_before": [3, 1]},
    "safety": {"auto_pause": True, "max_errors_in_row": 5, "no_reply_alert_after": 15, "pause_on_no_replies": False},
    "platforms": {
        "workana": {"enabled": True},
        "freelancer": {"enabled": False, "query": "", "jobs": [], "project_types": ["fixed", "hourly"],
                       "min_avg_price": 0, "check_minutes": 10, "max_per_check": 10, "milestone_percentage": 100,
                       "api_base": "https://www.freelancer.com/api"},
        "freelas99": {"enabled": False, "search_urls": [], "check_minutes": 20},
    },
    "browser": {"headless": False, "channel": "", "where": "yours"},
    "ui": {"port": 8787, "open_browser": True},
}

HEADER = """# BidPilot settings. You can edit them in the web interface (python -m bot ui) or here.
# Keys, tokens and logins are NOT in this file: they're in the encrypted vault.
"""


def merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = v
    return out


def migrate(raw):
    """Settings written by older versions use other names; translate them."""
    if isinstance(raw, dict) and int(raw.get("settings_version") or 1) < 2:
        # Version 2: matching projects are never skipped by a check, only held for you, and likely scams too
        # (older versions skipped them by default)
        sc = raw.get("scam")
        if isinstance(sc, dict) and sc.get("likely") == "skip":
            sc["likely"] = "hold"
        raw["settings_version"] = 2
    ar = (raw or {}).get("auto_reply")
    if isinstance(ar, dict):
        if "same_language_for" in ar and "my_languages" not in ar:
            ar["my_languages"] = ar["same_language_for"]
        if "default_language" in ar and "main_language" not in ar:
            ar["main_language"] = ar["default_language"]
        ar.pop("same_language_for", None)
        ar.pop("default_language", None)
    # YAML reads a bare `off` as false (and `on` as true): put the words back
    for section in ("auto_reply", "follow_ups"):
        sec = (raw or {}).get(section)
        if isinstance(sec, dict) and isinstance(sec.get("mode"), bool):
            sec["mode"] = "auto" if sec["mode"] else "off"
    # Older versions opened BidPilot's own browser window by default ("bidpilot"): your browser is the default now
    br = (raw or {}).get("browser")
    if isinstance(br, dict) and br.get("where") == "bidpilot":
        br["where"] = "yours"
    return raw or {}


def resolve_path(path):
    p = Path(path)
    return p if p.is_absolute() else DATA / p


def data_file(name):
    """A file in your data folder; seeded from the program's template the first time (e.g. profile.md)."""
    p = DATA / name
    if not p.exists() and (ROOT / name).exists() and DATA != ROOT:
        p.write_bytes((ROOT / name).read_bytes())
    return p


class Config:
    def __init__(self, path: str = "config.yaml"):
        self.path = resolve_path(path)
        if not self.path.exists():
            raise SystemExit(f"Config not found: {self.path}. Copy config.example.yaml to config.yaml first.")
        self.raw = migrate(yaml.safe_load(self.path.read_text(encoding="utf-8")) or {})
        self.data = merge(DEFAULTS, self.raw)
        d = self.data

        # Keys and tokens come from the encrypted vault (see apply_secrets), never from this file.
        self.api_key = self.tg_token = self.email_password = self.humanizer_key = self.freelancer_token = ""
        a = d["anthropic"]
        self.match_model = a["match_model"]
        self.write_model = a["write_model"]
        self.match_effort = a.get("match_effort") if a.get("match_effort") in EFFORTS else "off"
        self.write_effort = a.get("write_effort") if a.get("write_effort") in EFFORTS else "off"
        self.writing_style = d["writing_style"]
        self.prompts = d["prompts"]

        self.profile_path = data_file(d.get("profile_file", "profile.md"))
        self.profile = self.profile_path.read_text(encoding="utf-8") if self.profile_path.exists() else ""

        self.job_feed = d["job_feed"]
        # older config files have search_urls but no search_enabled: keep searching for them
        self.search_enabled = bool(d["search_enabled"]) if "search_enabled" in self.raw else bool(
            self.raw.get("search_urls"))
        self.search_urls = d.get("search_urls") or []
        self.filters = d["filters"]
        self.mode = d.get("mode", "dry-run")
        if self.mode not in ("dry-run", "approve", "auto"):
            raise SystemExit("mode must be dry-run, approve or auto")
        self.limits = d["limits"]

        n = d["notify"]
        self.tg_chat_id = str(n.get("telegram_chat_id", "") or "")
        self.check_inbox = n.get("check_workana_inbox", True)
        self.inbox_url = n.get("inbox_url", "https://www.workana.com/inbox")
        self.email = d["email"]
        self.humanizer = d["humanizer"]
        self.headless = bool(d["browser"].get("headless", False)) or os.environ.get("BIDPILOT_HEADLESS") == "1"
        # Docker ships only the bundled Chromium: an installed Chrome/Edge choice from your computer doesn't apply
        self.channel = None if IN_DOCKER else (d["browser"].get("channel") or None)
        # Where BidPilot opens Workana: your browser (background tabs, through BidPilot Connector), or, only if you
        # choose it, a browser window of its own
        self.browser_where = "own" if d["browser"].get("where") == "own" else "yours"
        self.ui = d["ui"]
        self.auto_reply = d["auto_reply"]
        for key in ("client_check", "quality_check", "duplicate_check", "pricing", "portfolio", "learning",
                    "bid_budget", "digest", "follow_ups", "wins", "safety", "platforms", "connects", "autopilot", "scam"):
            setattr(self, key, d[key])

    def apply_secrets(self, secrets: dict, strict=True):
        self.api_key = secrets.get("anthropic_api_key", "")
        self.tg_token = secrets.get("telegram_bot_token", "")
        self.email_password = secrets.get("email_app_password", "")
        self.humanizer_key = secrets.get("humanizer_api_key", "")
        self.freelancer_token = secrets.get("freelancer_oauth_token", "")
        if strict and self.mode == "approve" and not (self.tg_token and self.tg_chat_id):
            raise SystemExit("approve mode without the web interface needs Telegram: add telegram_bot_token with "
                             "`python -m bot keys` and set notify.telegram_chat_id. Or approve drafts in the web "
                             "interface: python -m bot ui")

    def lim(self, key, default):
        return self.limits.get(key, default)

    @staticmethod
    def save(path, data: dict):
        """Write settings (from the web interface or the CLI) back to config.yaml, in one step: whoever reads it
        meanwhile (the bot reloading, another page) never sees a half-written file, and a crash can't leave it
        empty."""
        p = resolve_path(path)
        text = HEADER + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110)
        tmp = p.with_name(f".{p.name}.{os.getpid()}-{threading.get_ident()}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            if p.exists():
                shutil.copymode(p, tmp)
            for attempt in range(6):
                try:
                    os.replace(tmp, p)
                    return
                except PermissionError:       # Windows: someone is reading it right now; a moment later
                    time.sleep(0.05 * (attempt + 1))
        except OSError:
            pass                              # e.g. config.yaml mounted on its own in Docker: written in place
        finally:
            tmp.unlink(missing_ok=True)
        p.write_text(text, encoding="utf-8")


def load_raw(path):
    p = resolve_path(path)
    return merge(DEFAULTS, migrate(yaml.safe_load(p.read_text(encoding="utf-8")) or {})) if p.exists() else copy.deepcopy(DEFAULTS)

