"""What happened to your proposals: replies and hires, broken down so you can see what works."""
import json
from datetime import datetime, timedelta

from .sites import NAMES

SPEED = [(15, "Under 15 min"), (60, "15-60 min"), (360, "1-6 h"), (None, "Over 6 h")]
PRICE = [(0.34, "Low end of budget"), (0.67, "Middle of budget"), (None, "High end of budget")]
SOURCES = {"telegram": "Telegram feed", "search": "Saved searches", "manual": "Pasted by you",
           "freelancer": "Freelancer.com search", "freelas99": "99Freelas search"}
DIMENSIONS = [("category", "Kind of work"), ("speed", "How fast you bid"), ("price", "Price in the budget"),
              ("source", "Where the job came from"), ("platform", "Site"), ("language", "Language")]
MIN_SAMPLE = 5


def _dt(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d.astimezone().replace(tzinfo=None) if d.tzinfo else d


def _bucket(value, buckets):
    if value is None:
        return None
    for limit, label in buckets:
        if limit is None or value < limit:
            return label
    return None


def _row_keys(r):
    sent = _dt(r.get("sent_at"))
    posted = _dt(r.get("posted_at"))
    minutes = (sent - posted).total_seconds() / 60 if sent and posted and sent >= posted else None
    ev = {}
    try:
        ev = json.loads(r.get("evaluation") or "{}")
    except ValueError:
        pass
    pos = r.get("price_position")
    try:
        pos = float(pos) if pos not in (None, "") else None
    except ValueError:
        pos = None
    lang = (r.get("language") or ev.get("language") or "")[:2].lower()
    return {
