"""Workana connects: reading them, counting them, and deciding which projects deserve one.

How Workana works (from its help center): one proposal costs one connect; weekly connects renew every Monday and
unused ones are lost; extra connects don't expire while a plan is active, and they're only used once the weekly
ones are gone.

The strategy:
  * weekly connects go to good matches, spread over the week (a daily share);
  * in the last hours before Monday, weekly connects that would be lost go to weaker matches, as long as the
    project isn't crowded;
  * extra connects (they don't come back) only go to strong matches, a few per week, keeping the last ones for
    exceptional matches.
"""
import math
import re
from datetime import datetime, timedelta

from .llm import CATEGORIES

RENEW_WEEKDAY = 0  # Monday

NUM = r"(\d{1,5})"
PATTERNS = {
    # the label, then "N of M" within a short distance (a "renewed in 5 days" line may sit in between)
    "weekly": re.compile(r"(?:weekly connects|conex(?:õ|o)es semanais|conexiones semanales)[\s\S]{0,80}?" + NUM +
                         r"\s*(?:of|de|/)\s*" + NUM, re.I),
    "extra": re.compile(r"(?:extra connects|conex(?:õ|o)es extras?|conexiones extras?)\D{0,24}?" + NUM, re.I),
    "renew": re.compile(r"(?:renewed in|renews in|renovad[ao]s? em|renovam em|renova em|se renuevan en|renovad[ao]s? en)"
                        r"\s*" + NUM + r"\s*(day|dia|día|hour|hora)", re.I),
    "level": re.compile(r"(?:current level is|nível atual é|nivel actual es)\s*:?\s*([A-Za-zÀ-ÿ]+)", re.I),
    "ranking": re.compile(r"Ranking Workana[\s:]+([^\n\t]{1,40})", re.I),
}
LEVELS = {"iron": "Iron", "ferro": "Iron", "hierro": "Iron", "bronze": "Bronze", "bronce": "Bronze",
          "silver": "Silver", "prata": "Silver", "plata": "Silver", "gold": "Gold", "ouro": "Gold", "oro": "Gold",
          "platinum": "Platinum", "platina": "Platinum", "platino": "Platinum", "hero": "Hero", "herói": "Hero",
          "héroe": "Hero"}


def parse(text, now=None):
    """Connects and level from page text (English, Portuguese, Spanish). None if the numbers aren't there."""
    now = now or datetime.now()
    t = re.sub(r"[ \t]+", " ", text or "")
    w = PATTERNS["weekly"].search(t)
    e = PATTERNS["extra"].search(t)
    if not w:   # without the weekly numbers a reading would look like "none left": don't trust half of it
        return None
    out = {}
    if w:
        out["weekly_left"], out["weekly_total"] = int(w.group(1)), int(w.group(2))
    if e:
        out["extra"] = int(e.group(1))
    r = PATTERNS["renew"].search(t)
    if r:
        n, unit = int(r.group(1)), r.group(2).lower()
        out["renews_at"] = (now + (timedelta(hours=n) if unit.startswith("h") else timedelta(days=n))).isoformat(timespec="minutes")
    lv = PATTERNS["level"].search(t)
    if lv:
        out["level"] = LEVELS.get(lv.group(1).lower(), lv.group(1).title())
    rk = PATTERNS["ranking"].search(t)
    if rk:
        out["ranking"] = rk.group(1).strip()
    return out


LOOKS_LIKE = re.compile(r"connect|conex|propost|proposal|\bbids?\b|cr[eé]dit|\d+\s*(?:of|de|/)\s*\d+", re.I)


def snippet(text, width=1500):
    """The part of a long page around the connects widget, for Claude."""
    m = re.search(r"connect|conex", text or "", re.I) or LOOKS_LIKE.search(text or "")
    if not m:
        return (text or "")[:width]
    start = max(0, m.start() - width // 3)
    return text[start:start + width]


def cycle(now, weekday=RENEW_WEEKDAY):
    """(start, end) of the current weekly connects cycle: from Monday 00:00 to the next Monday 00:00."""
    days = (now.weekday() - weekday) % 7
    start = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=7)


def cycle_for(account, now):
    """The weekly cycle, from your page's "renewed in N days" when it was read, else Monday to Monday."""
    start, end = cycle(now)
    r = _dt((account or {}).get("renews_at"))
    if r:
        r = r.replace(hour=0, minute=0, second=0, microsecond=0)
        while r <= now:
            r += timedelta(days=7)
        if r - now <= timedelta(days=7):
            start, end = r - timedelta(days=7), r
    return start, end


# ---------------------------------------------------------------- the rules
DEFAULT_RULES = {"normal_min_score": 70, "leftover_min_score": 55, "leftover_hours": 36, "extra_min_score": 85,
                 "extra_per_week": 15, "extra_keep": 20, "max_bids_low_match": 15, "category_adjust": {}}


def clamp(v, lo, hi, default):
    try:
        v = int(round(float(v)))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def rules_from(settings_connects, min_score, floor, plan=None, extra_left=None):
    """Effective rules: your settings, adjusted by the autopilot plan (if any), always inside safe bounds."""
    c = settings_connects or {}
    base = {
        "normal_min_score": clamp(min_score, 0, 100, 70),
        "leftover_min_score": clamp(c.get("leftover_min_score"), 0, 100, 55),
        "leftover_hours": clamp(c.get("leftover_hours"), 6, 96, 36),
        "extra_min_score": clamp(c.get("extra_min_score"), 0, 100, 85),
        "extra_per_week": clamp(c.get("extra_per_week"), 0, 500, 15),
        "extra_keep": clamp(c.get("extra_keep"), 0, 500, 20),
        "max_bids_low_match": clamp(c.get("max_bids_low_match"), 0, 1000, 15),
        "category_adjust": {},
    }
    if plan:
        p = plan.get("rules") or {}
        for k in ("normal_min_score", "leftover_min_score", "leftover_hours", "extra_min_score", "extra_per_week",
                  "max_bids_low_match"):
            if p.get(k) is not None:
                base[k] = p[k]
        base["category_adjust"] = dict(p.get("category_adjust") or {})
    return bounded(base, floor, extra_left)


def bounded(r, floor, extra_left=None):
    """No plan, setting or model can push the rules outside these limits."""
    floor = clamp(floor, 0, 100, 50)
    r = dict(r)
    r["normal_min_score"] = clamp(r["normal_min_score"], max(floor, 40), 98, 70)
    r["leftover_min_score"] = clamp(r["leftover_min_score"], floor, r["normal_min_score"], r["normal_min_score"])
    r["leftover_hours"] = clamp(r["leftover_hours"], 6, 96, 36)
    r["extra_min_score"] = clamp(r["extra_min_score"], r["normal_min_score"], 99, 85)
    top = 500 if extra_left is None else max(0, int(extra_left))
    r["extra_per_week"] = clamp(r["extra_per_week"], 0, top, min(15, top))
    r["extra_keep"] = clamp(r.get("extra_keep", 20), 0, 500, 20)
    r["max_bids_low_match"] = clamp(r["max_bids_low_match"], 0, 1000, 15)
    r["category_adjust"] = {k: clamp(v, -10, 20, 0) for k, v in (r.get("category_adjust") or {}).items()
                            if k in CATEGORIES and clamp(v, -10, 20, 0)}
    return r


# ---------------------------------------------------------------- where you stand right now
def state(account, now, sent_weekly_since, sent_extra_since, sent_today_weekly, extra_this_week):
    """Your connects now: the last reading, minus proposals sent since, with Monday renewals applied.

    sent_weekly_since(iso) / sent_extra_since(iso): proposals sent from each pool since a time."""
    if not account or account.get("weekly_left") is None:
        return {"known": False}
    start, end = cycle_for(account, now)
    read_at = _dt(account.get("read_at")) or now
    total = account.get("weekly_total")
    if total is None:
        total = account.get("weekly_left") or 0
    if read_at < start:   # renewed since the last reading: a fresh week
        weekly_left = max(0, int(total) - sent_weekly_since(start.isoformat(timespec="seconds")))
    else:
        weekly_left = max(0, int(account.get("weekly_left") or 0) - sent_weekly_since(account["read_at"]))
    extra = account.get("extra")
    extra_left = None if extra is None else max(0, int(extra) - sent_extra_since(account["read_at"]))
    hours_left = max(0.0, (end - now).total_seconds() / 3600)
    days_left = max(1, math.ceil(hours_left / 24))
    start_of_today = weekly_left + sent_today_weekly
    return {"known": True, "weekly_left": weekly_left, "weekly_total": int(total), "extra_left": extra_left,
            "renews_at": end.isoformat(timespec="minutes"), "hours_left": round(hours_left, 1), "days_left": days_left,
            "daily_target": max(1, math.ceil(start_of_today / days_left)) if start_of_today else 0,
            "sent_today_weekly": sent_today_weekly, "extra_this_week": extra_this_week,
            "level": account.get("level"), "ranking": account.get("ranking"), "plan": account.get("plan"),
            "plan_ends": account.get("plan_ends"), "read_at": account.get("read_at"), "source": account.get("source")}


def phase(st, rules):
    if not st.get("known"):
        return "unknown"
    if st["weekly_left"] > 0:
        return "leftover" if st["hours_left"] <= rules["leftover_hours"] else "weekly"
    if st["extra_left"]:
        return "extra"
    return "empty"


def decide(st, rules, score, category=None, bids=None):
    """(minimum score needed, reason it's higher/blocked, pool) for a project right now.
    minimum None = no connect should be spent on it."""
    adj = rules["category_adjust"].get(category or "", 0)
    normal = min(99, rules["normal_min_score"] + adj)
    ph = phase(st, rules)
    if ph == "unknown":
        return normal, None, None
    if ph == "weekly":
        if st["sent_today_weekly"] >= st["daily_target"]:
            return max(normal, rules["extra_min_score"]), "today's share of weekly connects is used", "weekly"
        return normal, None, "weekly"
    if ph == "leftover":
        need = min(normal, max(0, rules["leftover_min_score"] + adj))
        if score is not None and score < normal and bids is not None and bids > rules["max_bids_low_match"]:
            return None, f"a weaker match with {bids} bids already isn't worth a connect", "weekly"
        return need, None if need >= normal else "weekly connects that would be lost on Monday", "weekly"
    if ph == "extra":
        if st["extra_this_week"] >= rules["extra_per_week"]:
            return None, "this week's share of extra connects is used (they don't come back)", "extra"
        need = max(normal, rules["extra_min_score"])
        why = "weekly connects are used up; extra connects are for strong matches"
        if st["extra_left"] <= rules["extra_keep"]:
            need, why = max(need, 92), "keeping the last extra connects for exceptional matches"
        return need, why, "extra"
    return None, f"no connects left until {st['renews_at'][:10]}", None


def describe(st, rules):
    """One plain sentence about your connects and what they're used for right now."""
    if not st.get("known"):
        return "Connects not read yet: BidPilot reads them from Workana, or enter them in Settings."
    when = _dt(st["renews_at"])
    renew = f"renew {when.strftime('%a %b')} {when.day}" if when else "renew Monday"
    extra = "" if st["extra_left"] is None else f", {st['extra_left']} extra"
    head = f"Connects: {st['weekly_left']} of {st['weekly_total']} weekly ({renew}){extra}."
    ph = phase(st, rules)
    if ph == "weekly":
        tail = (f" Today's share is used, so only matches of {rules['extra_min_score']}+ until tomorrow."
                if st["sent_today_weekly"] >= st["daily_target"] else
                f" Weekly connects go to matches of {rules['normal_min_score']}+ (about {st['daily_target']} today).")
    elif ph == "leftover":
        tail = (f" They reset soon, so weaker matches of {rules['leftover_min_score']}+ get one too "
                f"(if fewer than {rules['max_bids_low_match']} bids).")
    elif ph == "extra":
        tail = (f" Weekly ones are used: extras go only to matches of {rules['extra_min_score']}+, "
                f"{max(0, rules['extra_per_week'] - st['extra_this_week'])} more this week.")
    else:
        tail = " None left until Monday."
    return head + tail


def _dt(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s))
    except ValueError:
        return None
    return d.astimezone().replace(tzinfo=None) if d.tzinfo else d

