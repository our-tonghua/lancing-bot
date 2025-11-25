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
