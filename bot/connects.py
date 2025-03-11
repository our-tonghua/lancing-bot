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
