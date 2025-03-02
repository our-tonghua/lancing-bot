"""Job notifications from Telegram.

Reads the channel, group or bot chat that posts new Workana jobs (for example the
Workana_BigStar channel), using YOUR Telegram account through Telegram's official API
(Telethon). A Telegram bot token can't do this: bots can't read channels they don't own.

Every `check_seconds` it fetches the messages newer than the last one seen, collects every
link in them (text, hidden links, buttons, link previews), keeps the Workana job links and
hands them to the bot, which pre-screens, opens and applies as usual.

The Telegram login is stored encrypted in the vault. It shows up in Telegram under
Settings > Devices as "BidPilot", where you can end it at any time.
"""
import asyncio
import logging
import platform
import re
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import requests

log = logging.getLogger("feed")

INVITE_RE = re.compile(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:\+|joinchat/)([A-Za-z0-9_-]{8,})/?$", re.I)
PUBLIC_RE = re.compile(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})/?$", re.I)
USERNAME_RE = re.compile(r"^@?([A-Za-z][A-Za-z0-9_]{3,31})$")
URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"'`{}|\\^\[\]]+"
                    r"|(?<![\w./@-])(?:[a-z0-9-]+\.)*workana\.com/[^\s<>\"'`{}|\\^\[\]]+", re.I)
JOB_PATH_RE = re.compile(r"^/(?:[a-z]{2}(?:[-_][a-z]{2})?/)?job/([A-Za-z0-9_\-%.]+?)/?$", re.I)


class FeedError(Exception):
    """A problem the user has to fix (wrong link, not a member, not logged in...)."""


# ---------------- links ----------------
def parse_source(text):
    """Returns ("invite", hash) | ("username", name) | ("id", int). Raises ValueError."""
    s = (text or "").strip()
    if s.lower().startswith("tg://"):
        q = parse_qs(urlsplit(s).query)
        if q.get("invite"):
            return "invite", q["invite"][0]
        if q.get("domain"):
            return "username", q["domain"][0]
    if m := INVITE_RE.match(s):
        return "invite", m.group(1)
    if m := PUBLIC_RE.match(s):
        return "username", m.group(1)
    if re.fullmatch(r"-?\d{5,}", s):
        return "id", int(s)
    if m := USERNAME_RE.match(s):
        return "username", m.group(1)
    raise ValueError("That isn't a Telegram link. Use an invite link (https://t.me/+...), "
                     "a public link (https://t.me/name), @name, or a numeric chat id.")


def _walk_urls(obj, out):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("url", "display_url") and isinstance(v, str):
                out.append(v)
            else:
                _walk_urls(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _walk_urls(v, out)


def links_in(text, data=None):
    """All links in a message: plain text, plus every `url` in the message data
    (hidden text links, inline buttons, link previews)."""
    found = [m.group(0).rstrip(".,;:!?)]}>*_'\"") for m in URL_RE.finditer(text or "")]
    if data is not None:
        _walk_urls(data, found)
    out = []
    for u in found:
        u = u.strip()
        if not u:
            continue
        if not re.match(r"^https?://", u, re.I):
            u = "https://" + u
        if u not in out:
            out.append(u)
    return out


def workana_job(url):
    """(slug, canonical_url) if the URL is a Workana project page, else None."""
    try:
        p = urlsplit(url)
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or not (host == "workana.com" or host.endswith(".workana.com")):
        return None
    m = JOB_PATH_RE.match(p.path)
    if not m:
        return None
    slug = m.group(1)
    return slug, f"https://www.workana.com/job/{slug}"


def _follow(url, allowed_domains, timeout=8):  # kept for compatibility
    """Follow redirects of a link, only for domains you allowed (e.g. a link shortener)."""
    host = (urlsplit(url).hostname or "").lower()
    if not any(host == d or host.endswith("." + d) for d in allowed_domains):
        return None
    try:
        r = requests.get(url, allow_redirects=True, timeout=timeout, stream=True,
                         headers={"User-Agent": "Mozilla/5.0 (BidPilot link check)"})
        final = r.url
        r.close()
    except Exception:
        return None
    return workana_job(final)


def _project_link(url, domains):
    """{"platform","slug","url"} for a project link (Workana, 99Freelas), following allowed redirects."""
    from .sites import detect
    j = workana_job(url)
    if j:
        return {"platform": "workana", "slug": j[0], "url": j[1]}
    d = detect(url)
    if d:
        return d
    if domains:
        host = (urlsplit(url).hostname or "").lower()
        if any(host == x or host.endswith("." + x) for x in domains):
            try:
                r = requests.get(url, allow_redirects=True, timeout=8, stream=True,
                                 headers={"User-Agent": "Mozilla/5.0 (BidPilot link check)"})
                final = r.url
                r.close()
            except Exception:
                return None
            return _project_link(final, ())
    return None


def job_links(urls, follow_domains=()):
    """Split links into project links [{"platform","slug","url"}] and other links."""
    domains = [d.strip().lower().lstrip(".") for d in (follow_domains or []) if d and d.strip()]
    jobs, others = [], []
    for u in urls:
        j = _project_link(u, domains)
        if j:
