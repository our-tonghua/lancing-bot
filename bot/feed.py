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
            if j["slug"] not in [x["slug"] for x in jobs]:
                jobs.append(j)
        else:
            others.append(u)
    return jobs, others


def _title(entity):
    return (getattr(entity, "title", None) or " ".join(
        x for x in (getattr(entity, "first_name", None), getattr(entity, "last_name", None)) if x)
            or getattr(entity, "username", None) or "chat")


def _kind(entity):
    name = type(entity).__name__
    if name == "Channel":
        return "group" if getattr(entity, "megagroup", False) else "channel"
    if name in ("Chat", "ChatForbidden"):
        return "group"
    if name == "User":
        return "bot" if getattr(entity, "bot", False) else "person"
    return name.lower()


def _mask_phone(phone):
    p = re.sub(r"\D", "", phone or "")
    return f"+{p[:2]}•••{p[-3:]}" if len(p) > 5 else ""


FRIENDLY = {
    "PhoneNumberInvalidError": "That phone number isn't valid. Use international format, e.g. +37360000000.",
    "PhoneNumberBannedError": "Telegram says this phone number is banned.",
    "PhoneCodeInvalidError": "Wrong code. Check the code Telegram sent you and try again.",
    "PhoneCodeExpiredError": "That code expired. Start the login again to get a new one.",
    "PasswordHashInvalidError": "Wrong Telegram password (your Telegram two-step verification password).",
    "ApiIdInvalidError": "Telegram rejected the API ID / API hash. Copy them again from my.telegram.org.",
    "InviteHashExpiredError": "That invite link has expired. Ask for a new one.",
    "InviteHashInvalidError": "That invite link isn't valid.",
    "UsernameNotOccupiedError": "No Telegram chat has that name.",
    "UsernameInvalidError": "No Telegram chat has that name.",
    "ChannelPrivateError": "That channel is private and your account isn't in it.",
}


def friendly(e):
    name = type(e).__name__
    if name == "FloodWaitError":
        return f"Telegram asks to wait {getattr(e, 'seconds', '?')} seconds before trying again."
    if isinstance(e, (FeedError, ValueError)):
        return str(e)
    return FRIENDLY.get(name, f"{name}: {e}")


# ---------------- service ----------------
class FeedService:
    def __init__(self, vault, store, get_settings, on_job, on_event=None):
        self.vault = vault
        self.store = store
        self.get_settings = get_settings      # returns the current job_feed settings dict
        self.on_job = on_job                  # called with {"slug","url","text","posted","source"}
        self.on_event = on_event or (lambda level, text: None)
        self.client = None
        self.entity = None
        self.entity_source = None
        self.task = None
        self.pending = {}
        self._lock = threading.Lock()
        self.status = {"state": "off", "title": "", "kind": "", "error": "", "account": "",
                       "last_check": "", "last_job": "", "jobs_found": 0, "messages_seen": 0}
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="telegram-feed", daemon=True)
        self._thread.start()

    # ----- thread plumbing -----
    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def call(self, coro, timeout=120):
        """Run a coroutine on the feed's own event loop from any thread."""
        try:
            return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)
        except Exception as e:
            raise FeedError(friendly(e)) from e

    def snapshot(self):
        with self._lock:
            return dict(self.status)

    def _set(self, **kw):
        with self._lock:
            self.status.update(kw)

    # ----- client -----
    def _creds(self):
        s = self.vault.secrets
        api_id = str(s.get("telegram_api_id", "")).strip()
        api_hash = str(s.get("telegram_api_hash", "")).strip()
        if not (api_id.isdigit() and api_hash):
            raise FeedError("Add your Telegram API ID and API hash first (free, from my.telegram.org).")
        return int(api_id), api_hash

    async def _client(self, new_session=False):
        if self.client is not None and not new_session:
            if not self.client.is_connected():
                await self.client.connect()
            return self.client
        if self.client is not None:
            await self.client.disconnect()
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        api_id, api_hash = self._creds()
        session = "" if new_session else (self.vault.get_private("telegram_session") or "")
        self.client = TelegramClient(StringSession(session), api_id, api_hash, device_model="BidPilot",
                                     system_version=platform.system() or "PC", app_version="1.0",
                                     receive_updates=False)
        await self.client.connect()
        return self.client

    async def _authorized_client(self):
        if not self.vault.get_private("telegram_session"):
            raise FeedError("Log in to Telegram first.")
        c = await self._client()
        if not await c.is_user_authorized():
            raise FeedError("Log in to Telegram first.")
        return c

    async def _resolve(self, source):
        from telethon import functions
        kind, val = parse_source(source)
        c = await self._authorized_client()
        if kind == "invite":
            res = await c(functions.messages.CheckChatInviteRequest(hash=val))
            if type(res).__name__ in ("ChatInviteAlready", "ChatInvitePeek"):
                return res.chat
            raise FeedError(f"Your Telegram account isn't a member of “{getattr(res, 'title', 'this chat')}”. "
                            "Open the link in Telegram and join it first.")
        if kind == "id":
            try:
                return await c.get_entity(val)
            except ValueError:
                await c.get_dialogs(limit=300)
                return await c.get_entity(val)
        return await c.get_entity(val)

    # ----- login (phone -> code -> optional Telegram password) -----
    async def _login_start(self, phone):
        phone = re.sub(r"[^\d+]", "", phone or "")
        if not re.fullmatch(r"\+?\d{7,15}", phone):
            raise FeedError("Enter your phone number in international format, e.g. +37360000000.")
        c = await self._client(new_session=True)
        sent = await c.send_code_request(phone)
        self.pending = {"phone": phone, "hash": sent.phone_code_hash}
        return "code_sent"

    async def _login_code(self, code):
        from telethon import errors
        if not self.pending:
            raise FeedError("Start the Telegram login again.")
        try:
            await self.client.sign_in(phone=self.pending["phone"], code=re.sub(r"\D", "", code or ""),
                                      phone_code_hash=self.pending["hash"])
        except errors.SessionPasswordNeededError:
            return "password_needed"
        return await self._login_finish()

    async def _login_password(self, password):
        await self.client.sign_in(password=password)
        return await self._login_finish()

    async def _login_finish(self):
        me = await self.client.get_me()
        self.vault.set_private("telegram_session", self.client.session.save())
        self.pending = {}
        self._set(account=f"{_title(me)} {_mask_phone(getattr(me, 'phone', ''))}".strip(), error="")
        self.on_event("info", f"Telegram connected as {_title(me)}")
        self._restart_now()
        return "done"

    async def _logout(self):
        try:
            c = await self._authorized_client()
            await c.log_out()
        except Exception:
            pass
        self.vault.set_private("telegram_session", None)
        self.client = None
        self.entity = None
        self._set(state="not-logged-in", account="", title="", error="")
        if self.task:
            self.task.cancel()

    # ----- reading the feed -----
    async def _poll_once(self, st):
        c = await self._authorized_client()
        if not self.status.get("account"):
            me = await c.get_me()
            self._set(account=f"{_title(me)} {_mask_phone(getattr(me, 'phone', ''))}".strip())
        if self.entity is None or self.entity_source != st["source"]:
            self._set(state="connecting", error="")
            self.entity = await self._resolve(st["source"])
            self.entity_source = st["source"]
            self._set(title=_title(self.entity), kind=_kind(self.entity))
        key = f"feed_last_id:{type(self.entity).__name__}:{self.entity.id}"
        last = int(self.store.kv_get(key, "0") or 0)
        msgs = await c.get_messages(self.entity, limit=50 if last == 0 else 100, min_id=last)
        cutoff = datetime.now(timezone.utc) - timedelta(hours=float(st.get("catch_up_hours", 3) or 0))
        new_last = last
        for m in sorted(msgs, key=lambda m: m.id):
            new_last = max(new_last, m.id)
            if m.date and m.date < cutoff:
                continue  # old post: other freelancers have already bid
            await self._handle(m, st)
        if new_last != last:
            self.store.kv_set(key, new_last)
        self._set(state="listening", error="", last_check=datetime.now().isoformat(timespec="seconds"))

    async def _handle(self, m, st):
        text = m.message or ""
        try:
            data = m.to_dict()
        except Exception:
            data = None
        urls = links_in(text, data)
        jobs, _ = await self.loop.run_in_executor(None, job_links, urls, st.get("follow_link_domains") or [])
        with self._lock:
            self.status["messages_seen"] += 1
        for j in jobs:
            with self._lock:
                self.status["jobs_found"] += 1
                self.status["last_job"] = datetime.now().isoformat(timespec="seconds")
            self.on_job({**j, "text": text[:4000], "source": "telegram", "posted": m.date.isoformat() if m.date else ""})

    async def _loop(self):
        backoff = 5
        while True:
            st = self.get_settings()
            if not st.get("enabled") or not st.get("source"):
                self._set(state="off")
                return
            try:
                self._creds()
                if not self.vault.get_private("telegram_session"):
                    self._set(state="not-logged-in", error="Log in to Telegram to read the job feed.")
                    return
                await self._poll_once(st)
                backoff = 5
                await asyncio.sleep(max(15, int(st.get("check_seconds", 30) or 30)))
            except asyncio.CancelledError:
                raise
            except FeedError as e:
                state = "needs-credentials" if "API ID" in str(e) else (
                    "not-logged-in" if "Log in" in str(e) else "error")
                self._set(state=state, error=str(e))
                return
            except Exception as e:
                name = type(e).__name__
                if name in ("AuthKeyUnregisteredError", "SessionRevokedError", "SessionExpiredError",
                            "AuthKeyDuplicatedError", "UserDeactivatedError", "UserDeactivatedBanError"):
                    self.vault.set_private("telegram_session", None)
                    self.client = None
                    self._set(state="not-logged-in", account="", error="Your Telegram login ended. Log in again.")
                    self.on_event("error", "Telegram login ended; the job feed stopped. Log in again.")
                    return
                if name == "FloodWaitError":
                    wait = int(getattr(e, "seconds", 60)) + 5
                    self._set(state="waiting", error=f"Telegram asked to wait {wait} s.")
                    await asyncio.sleep(wait)
                    continue
                if isinstance(e, (ValueError,)) or name in FRIENDLY:
                    self._set(state="error", error=friendly(e))
                    self.on_event("error", f"Job feed: {friendly(e)}")
                    return
                log.warning("Job feed error: %s", friendly(e))
                self._set(state="reconnecting", error=friendly(e))
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)

    def _restart_now(self):
        if self.task and not self.task.done():
            self.task.cancel()
        self.entity = None
        self.task = self.loop.create_task(self._loop())

    # ----- public API (call from any thread) -----
    def restart(self):
        """Start (or restart after a settings change) reading the feed."""
        self.loop.call_soon_threadsafe(self._restart_now)

    def poll_now(self):
        st = self.get_settings()
        if st.get("enabled") and st.get("source"):
            self.call(self._poll_once(st))

    def login_start(self, phone):
        return self.call(self._login_start(phone))

    def login_code(self, code):
        return self.call(self._login_code(code))

    def login_password(self, password):
        return self.call(self._login_password(password))

    def logout(self):
        return self.call(self._logout())

    def test(self, source, follow_domains=()):
        async def _t():
            c = await self._authorized_client()
            ent = await self._resolve(source)
            out = []
            for m in await c.get_messages(ent, limit=5):
                try:
                    data = m.to_dict()
                except Exception:
                    data = None
                urls = links_in(m.message or "", data)
                jobs, others = await self.loop.run_in_executor(None, job_links, urls, follow_domains)
                out.append({"date": m.date.isoformat() if m.date else "", "text": (m.message or "")[:400],
                            "jobs": [j["url"] for j in jobs], "other_links": others[:5]})
            return {"title": _title(ent), "kind": _kind(ent), "messages": out}
        return self.call(_t())

    def shutdown(self):
        async def _s():
            if self.task:
                self.task.cancel()
            if self.client:
                await self.client.disconnect()
        try:
            self.call(_s(), timeout=10)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)

