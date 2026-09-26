"""Workana in your own browser, through BidPilot Connector.

BidPilot hands the connector one step at a time (open this page, read it, fill in this field, click Send) and waits
for the answer. The connector asks BidPilot for work over a long poll to 127.0.0.1, so nothing leaves this computer.
In your browser, BidPilot works in a tab of its own, opened in the background, and only on the freelance sites;
your browser's Workana login is used as it is and never copied anywhere.
"""
import logging
import re
import threading
import time
from collections import deque
from urllib.parse import urljoin, urlsplit

from .safety import AttentionNeeded, check as safety_check
from .sites import SITES, WORKANA, path_matches
from .typist import CHANGED, same_page, same_words
from .workana import CHECK_CLEARS_IN, JOB_RE, NotLoggedIn, WindowClosed, pause

log = logging.getLogger("bridge")
CONNECT_WAIT = 40     # seconds a step waits for the connector to check in (it does at least every 30 s)


class BrowserAway(AttentionNeeded):
    """Your browser didn't answer: it's closed, asleep, or BidPilot Connector isn't connected."""

    def __init__(self, url="", detail="BidPilot can't reach your browser"):
        super().__init__("browser", detail, url)


class BridgeError(RuntimeError):
    def __init__(self, message, code=""):
        super().__init__(message)
        self.code = code


class Bridge:
    """The command channel. The connector long-polls poll(): it hands in the answers to earlier steps and takes the
    next ones. BidPilot's runner calls call() and waits for the answer."""
    POLL_WAIT = 20        # seconds a poll waits for work before it returns empty
    ALIVE = 45            # a connector seen this recently is there (it checks in at least every 30 seconds)
    BUSY = 150            # ...or one still working on a step it took this recently

    def __init__(self):
        self.cond = threading.Condition()
        self.pending = deque()
        self.results = {}
        self.waiting = set()
        self.handed = {}          # step id -> until when the connector may work on it (it counts as there meanwhile)
        self.allow = {}           # step id -> how long that step may take
        self.seen = 0.0
        self.version = ""
        self.seq = 0
        self.gen = 0              # only the newest poll takes work (an older one may belong to a stopped connector)
        self.paired = None        # False: no browser was ever connected, so there's nothing to wait for

    def _alive(self, now=None):
        now = now or time.time()
        return now - self.seen < self.ALIVE or any(now < t for t in self.handed.values())

    def connected(self):
        with self.cond:
            return self._alive()

    def status(self):
        with self.cond:
            return {"connected": self._alive(), "version": self.version,
                    "seen_ago": round(time.time() - self.seen) if self.seen else None}

    def call(self, op, args=None, timeout=60, wait_connect=None):
        """Runs one step in your browser and returns its answer. BrowserAway if the connector doesn't show up within
        wait_connect seconds or goes away; BridgeError if the step failed there."""
        wait_connect = CONNECT_WAIT if wait_connect is None else wait_connect
        if self.paired is False:
            raise BrowserAway(detail="No browser is connected to BidPilot yet")
        with self.cond:
            end = time.time() + wait_connect
            while not self._alive():
                left = end - time.time()
                if left <= 0:
                    raise BrowserAway()
                self.cond.wait(min(left, 1.0))
            self.seq += 1
            cid = self.seq
            self.pending.append({"id": cid, "op": op, "args": args or {}})
            self.waiting.add(cid)
            self.allow[cid] = timeout
            self.cond.notify_all()
            end = time.time() + timeout + self.POLL_WAIT
            try:
                while cid not in self.results:
                    now = time.time()
                    if now >= end:
                        raise BridgeError(f"Your browser didn't finish this step in time ({op}).", "timeout")
                    if not self._alive(now):
                        raise BrowserAway()
                    self.cond.wait(min(end - now, 1.0))
                res = self.results.pop(cid)
            finally:
                self.waiting.discard(cid)
                self.allow.pop(cid, None)
                self.handed.pop(cid, None)
                self.results.pop(cid, None)
                if any(c["id"] == cid for c in self.pending):      # nobody took it: it's not wanted any more
                    self.pending = deque(c for c in self.pending if c["id"] != cid)
        if res.get("ok"):
            return res.get("value")
        raise BridgeError(str(res.get("error") or "Your browser couldn't do this step."), str(res.get("code") or ""))

    def give_back(self, cmds):
        """Steps handed out in an answer that never reached the connector go back to the front of the line."""
        with self.cond:
            for c in reversed(cmds or []):
                if c["id"] in self.waiting and c["id"] in self.handed:
                    self.handed.pop(c["id"], None)
                    self.pending.appendleft(c)
            self.cond.notify_all()

    def poll(self, results=None, version="", wait=None):
        """The connector checks in: hands in answers and takes the next steps (or none, after `wait` seconds)."""
        wait = self.POLL_WAIT if wait is None else wait
        with self.cond:
            self.gen += 1
            me = self.gen
            self.seen = time.time()
            if version:
                self.version = str(version)[:20]
            for r in results or []:
                cid = r.get("id") if isinstance(r, dict) else None
                if isinstance(cid, int) and cid in self.waiting:
                    self.results[cid] = r
                self.handed.pop(cid, None)
            self.cond.notify_all()
            end = time.time() + wait
            while not self.pending and me == self.gen:
                left = end - time.time()
                if left <= 0:
                    break
                self.cond.wait(left)
            self.seen = time.time()
            if me != self.gen:
                return []                      # a newer poll came in: that one takes the work
            cmds = list(self.pending)
            self.pending.clear()
            for c in cmds:     # a step that may take long (typing a reply) keeps the connector "there" that long
                self.handed[c["id"]] = time.time() + max(self.BUSY, self.allow.get(c["id"], 0) + 30)
            return cmds


BRIDGE = Bridge()


class _Tab:
    """What the engine reads of a page: its address."""
    url = ""


class YourBrowser:
    """Workana (and 99Freelas) in your own browser through BidPilot Connector, with the same steps as BidPilot's own
    browser. BidPilot opens a tab of its own there, in the background, and closes it between jobs."""
    yours = True
    headless = False          # a security check shows up in your browser, where you can pass it

    def __init__(self, cfg, bridge=None):
        self.cfg = cfg
        self.bridge = bridge or BRIDGE
        self.note = lambda text: None
        self.page = _Tab()
        self._open = False

    # ---------- the connector ----------
    def _op(self, op, timeout=60, **args):
        try:
            r = self.bridge.call(op, args, timeout=timeout)
        except BridgeError as e:
            if e.code == "tab_gone":
                self._open = False
                raise WindowClosed("BidPilot's tab in your browser was closed while it was working on this.") from e
            raise
        if isinstance(r, dict) and r.get("url"):
            self.page.url = r["url"]
        return r

    def _run(self, fn, arg=None, timeout=30):
        return (self._op("run", timeout=timeout, fn=fn, arg=arg) or {}).get("value")

    def state(self):
        return "ok" if self.bridge.connected() else "browser"

    def show(self):
        """Brings BidPilot's tab to the front (for a security check only you can pass)."""
        try:
            self._op("show", timeout=10)
        except Exception as e:
            log.info("Couldn't show BidPilot's tab: %s", e)

    def done(self):
        """Between jobs: BidPilot's tab in your browser closes."""
        if self._open:
            self.close()

    def session_state(self):
        return None           # your browser keeps its own login

    def close(self):
        self._open = False
        try:
            if self.bridge.connected():
                self.bridge.call("close", {}, timeout=10, wait_connect=0)
        except Exception:
            pass

    def is_logged_in(self, inbox_url):
        try:
            self.goto(inbox_url)
            return True
        except NotLoggedIn:
            return False

    # ---------- navigation ----------
    def site_name(self):
        host = urlsplit(self.page.url).hostname or ""
        return next((s.name for s in SITES.values() if host.endswith(s.host)), "The site")

    def page_check(self, unreadable=None):
        for _ in range(3):
            try:
                return safety_check(self._run("signals") or {})
            except BrowserAway:
                raise
            except Exception:
                time.sleep(0.7)
        return unreadable

    def goto(self, url):
        self._op("goto", timeout=100, url=url)
        self._open = True
        watch = getattr(self.cfg, "safety", {}).get("auto_pause", True)
        found = self.page_check() if watch else None
        if found and found[0] == "captcha":
            # Cloudflare's check often passes by itself after a few seconds: it gets that chance before you're asked
            end = time.time() + CHECK_CLEARS_IN
            while found and found[0] == "captcha" and time.time() < end:
                time.sleep(1.5)
                found = self.page_check(unreadable=found)
            if not found:
                try:
                    self._op("run", timeout=20, fn="quiet", arg={"ms": 800, "max": 8000})
                except Exception:
                    pass
                found = self.page_check()
        else:
            pause(0.8, 2.0)
        if "/login" in self.page.url or "/signin" in self.page.url or "/entrar" in self.page.url:
            raise NotLoggedIn(f"{self.site_name()} asked to log in, in your browser. Log in there.")
        if found:
            raise AttentionNeeded(found[0], f"{self.site_name()} shows {found[1]}", self.page.url)

    def text(self, limit=15000):
        return re.sub(r"\n{3,}", "\n\n", self._run("text") or "")[:limit]

    def body_text(self, limit=60000):
        return re.sub(r"\n{3,}", "\n\n", self._run("bodyText") or "")[:limit]

    def profile_links(self):
        return self._run("profileLinks") or []

    def outside_links(self):
        return self._run("outsideLinks") or []

    def screenshot(self, name):
        return None           # pictures come from BidPilot's own browser only

    # ---------- pages ----------
    def list_projects(self, search_url, site=WORKANA):
        self.goto(search_url)
        out, seen = [], set()
        for h in self._run("hrefs") or []:
            j = path_matches(site, h or "", self.page.url)
            if j and j[0] not in seen:
                seen.add(j[0])
                out.append(j)
        return out

    def read_project(self, url, site=WORKANA):
        self.goto(url)
        bid = None
        for h in self._run("hrefs") or []:
            if h and site.bid_link_hint and site.bid_link_hint in h:
                bid = urljoin(self.page.url, h)
                break
        if not bid:
            c = self._run("bidControl", list(site.bid_words)) or {}
            if c.get("found"):
                href = c.get("href") or ""
                bid = urljoin(self.page.url, href) if href and not href.startswith("#") else "click:" + url
        return self.text(), bid

    def open_form(self, bid_url, site=WORKANA):
        if bid_url.startswith("click:"):
            self.goto(bid_url[6:])
            self._op("click", timeout=60, fn="clickBidControl", arg=list(site.bid_words))
            pause(2, 4)
        else:
            self.goto(bid_url)
        form = self._run("collectFields")
        if not any(f["kind"] in ("textarea", "richtext") for f in form["fields"]):
            raise RuntimeError("No proposal text box found on the bid page "
                               "(project closed, no bids left, or Workana changed the page).")
        return form

    def fill(self, form, values):
        kinds = {f["idx"]: f["kind"] for f in form["fields"]}
        for item in values:
            idx, value = item["idx"], str(item["value"])
            kind = kinds.get(idx)
            if kind in (None, "button"):
                continue
            try:
                self._run("fill", {"idx": idx, "kind": kind, "value": value})
            except (WindowClosed, BrowserAway):
                raise
            except Exception as e:
                raise RuntimeError(f"Could not fill field {idx} ({kind}): {e}")
            pause(0.4, 1.2)

    def submit(self, form, submit_idx=None):
        """Clicks the send button in your browser. Returns (ok, message). WindowClosed only when nothing was clicked
        (so it's safe to try again)."""
        buttons = [f for f in form["fields"] if f["kind"] == "button"]
        target = next((b for b in buttons if b["idx"] == submit_idx), None)
        if not target:
            words = ["send", "enviar", "submit", "place bid", "postular", "publicar", "proposal", "propuesta",
                     "proposta"]
            target = next((b for b in reversed(buttons) if any(w in b["label"].lower() for w in words)), None)
        if not target:
            return False, "Could not identify the send button."
        before = self.page.url
        r = self._op("click", timeout=60, fn="clickIdx", arg=target["idx"]) or {}
        if not r.get("clicked"):
            raise WindowClosed("The send button wasn't on the page any more, so nothing was sent.")
        if r.get("gone"):
            return False, ("BidPilot's tab in your browser was closed right after it clicked Send, so it couldn't check "
                           "that the proposal went out. Look at the project on Workana before sending it again.")
        pause(2, 4)
        try:
            st = self._run("formState", before) or {}
        except Exception:
            return False, ("BidPilot couldn't check the page after it clicked Send. Look at the project on Workana "
                           "before sending it again.")
        if st.get("still"):
            return False, "Form is still on screen after clicking send. " + (st.get("errors") or "No error message found.")
        return True, f"Sent (now at {st.get('url') or self.page.url})"

    def inbox_text(self, url):
        self.goto(url)
        return self.text(6000)

    # ---------- client conversations ----------
    def list_conversations(self, inbox_url, pattern):
        self.goto(inbox_url)
        return self._run("listConversations", pattern) or []

    def read_thread(self, url, limit=9000):
        self.goto(url)
        t = self.text(200000)
        slugs = []
        for h in self._run("hrefs") or []:
            m = JOB_RE.search(h or "")
            if m and "/jobs" not in (h or "").split("?")[0] and m.group(1) not in slugs:
                slugs.append(m.group(1))
        return t[-limit:], slugs

    def fill_message(self, text):
        info = self._run("fillMessage", text) or {}
        if not info.get("box"):
            raise RuntimeError("No message box found in this conversation (Workana may have changed the page).")
        pause(0.8, 2.0)
        return info

    def type_message(self, text, keys):
        """Types the reply into the box a few characters at a time; BidPilot Connector keeps the pace. Returns the
        box info, or None if it couldn't type it all (an older connector, or the page changed): then it's pasted."""
        total = sum(w for _, w in keys) / 1000
        try:
            r = self._op("type", timeout=int(60 + total * 1.3), keys=keys) or {}
        except BridgeError as e:
            if e.code == "unknown":
                log.info("BidPilot Connector %s can't type replies (1.2.0 can): reload it on chrome://extensions.",
                         self.bridge.version or "?")
                return None
            raise
        if not r.get("box"):
            raise RuntimeError("No message box found in this conversation (Workana may have changed the page).")
        if not r.get("typed") or not same_words(self._run("boxValue"), text):
            return None
        pause(0.6, 1.4)
        return r

    def send_message(self, text, send_with_enter=False, keys=None, expect=None):
        """expect: the conversation's address when BidPilot read it. The message is only sent there."""
        start = expect or self.page.url
        if not same_page(self.page.url, start):
            return False, CHANGED
        info = self.type_message(text, keys) if keys else None
        if info is None:
            if keys and not same_page(self.page.url, start):
                return False, CHANGED       # never put the message into another page
            info = self.fill_message(text)
        if not same_page(self.page.url, start):
            return False, CHANGED           # ...nor send it there
        before = self.page.url
        if info.get("send"):
            r = self._op("click", timeout=40, fn="clickSend") or {}
        elif send_with_enter:
            r = self._op("click", timeout=40, fn="pressEnter") or {}
        else:
            return False, ("Couldn't find the Send button. If Enter sends messages on Workana, turn on "
                           "“Press Enter to send” in Settings, Replies to clients.")
        if not r.get("clicked"):
            return False, "Couldn't click Send in the conversation (the page changed). Check the conversation."
        if r.get("gone"):
            return False, "BidPilot's tab in your browser was closed right after it clicked Send. Check the conversation."
        pause(2, 3.5)
        snippet = re.sub(r"\s+", " ", text)[:40].lower()
        page_text = re.sub(r"\s+", " ", self.text(200000)).lower()
        v = self._run("boxValue")
        cleared = v is None or not str(v).strip()
        if cleared or snippet in page_text or self.page.url != before:
            return True, "Sent"
        return False, "The message is still in the box after clicking Send; Workana may have refused it."

