"""Drives Workana in a real browser window with your own logged-in session.

Workana has no public API and its page markup changes, so this module avoids
hard-coded CSS selectors where it can:
  * project links are found by their URL pattern (/job/<slug>);
  * project pages are read as plain text and interpreted by Claude;
  * the proposal form's fields are listed with their labels, and Claude decides
    what goes in each one.
"""
import logging
import random
import re
import time
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import sync_playwright

from .config import DATA, ROOT
from .pagejs import page_fn
from .safety import PAGE_SIGNALS_JS, AttentionNeeded, check as safety_check
from .sites import SITES, WORKANA, path_matches
from .typist import CHANGED, same_page, same_words

log = logging.getLogger("workana")

BASE = "https://www.workana.com"
CHECK_CLEARS_IN = 20     # seconds Cloudflare's check gets to pass by itself (it often does) before BidPilot asks you
JOB_RE = re.compile(r"/job/([A-Za-z0-9_\-%.]+)")
BID_WORDS = ["place a bid", "send proposal", "send a proposal", "make a proposal", "hacer una propuesta",
             "enviar propuesta", "enviar proposta", "fazer uma proposta", "postularme", "candidatar"]

# What BidPilot runs in the page: one copy (page.js), shared with BidPilot Connector in your browser
COLLECT_FIELDS_JS = page_fn("collectFields")          # the proposal form's fields, marked for filling in
LIST_CONVERSATIONS_JS = page_fn("listConversations")  # conversations in the inbox
MESSAGE_BOX_JS = page_fn("messageBox")                # a conversation's message box and Send button
TYPE_START_JS = page_fn("typeStart")                  # ...emptied, to type a reply into it
TYPE_MORE_JS = page_fn("typeMore")                    # the next few characters of the reply
PROFILE_LINKS_JS = page_fn("profileLinks")            # your profile's address, from your dashboard
OUTSIDE_LINKS_JS = page_fn("outsideLinks")            # links that leave Workana (for the profile import)


class NotLoggedIn(Exception):
    pass


class WindowClosed(RuntimeError):
    """BidPilot's browser window (or the whole browser) went away in the middle of a step, before
    anything was clicked. The step can be repeated in a new window."""


WINDOW_MSG = ("BidPilot's browser window was closed, so it opened a new one (your login is kept). To work without "
              "a window, turn off “Show the browser window while working” in Settings, Browser.")


def pause(a=1.0, b=3.0):
    time.sleep(random.uniform(a, b))


class Workana:
    """The login session (cookies) lives only in memory while the bot runs and is saved
    encrypted in session.enc. The browser itself runs with a throwaway profile."""

    def __init__(self, cfg, session_state=None, pw=None, headless=None, saved_login=None):
        """pw: a running Playwright instance to share (only one can run per thread).
        saved_login: returns the latest saved login, for when the browser has to be started again."""
        self.cfg = cfg
        self.headless = cfg.headless if headless is None else headless
        self.note = lambda text: None            # the bot sets this to log what happened to the window
        self._saved_login = saved_login or (lambda: session_state)
        self.shots = DATA / "screenshots"
        self.shots.mkdir(exist_ok=True)
        self._own_pw = pw is None
        self._pw = pw or sync_playwright().start()
        self._start(session_state)

    def _start(self, session_state):
        self.browser = self._pw.chromium.launch(headless=self.headless, channel=self.cfg.channel)
        self.ctx = self.browser.new_context(storage_state=session_state or None,
                                            viewport={"width": 1280, "height": 900}, locale="en-US")
        self._new_page()

    def _new_page(self):
        self.page = self.ctx.new_page()
        self._crashed = False
        self.page.on("crash", lambda _p: setattr(self, "_crashed", True))

    # ---------- the window ----------
    def state(self):
        """'ok', 'window' (its window was closed, or the tab crashed) or 'browser' (the browser quit).
        Playwright only hears that a window was closed during a call, so this makes a small one to the
        browser itself (never to the page, which could be busy)."""
        try:
            self.ctx.cookies("https://www.workana.com")
        except Exception:
            return "browser"
        return "window" if self.page.is_closed() or self._crashed else "ok"

    def _ensure_window(self):
        """Before opening a page: replace a window you closed, or start again a browser that quit."""
        st = self.state()
        if st == "window":
            crashed = self._crashed
            try:
                if not self.page.is_closed():
                    self.page.close()
            except Exception:
                pass
            self._new_page()
            self.note("BidPilot's browser tab crashed, so it opened a new one." if crashed else
                      WINDOW_MSG if not self.headless else "BidPilot's browser page closed, so it opened a new one.")
        elif st == "browser":
            try:
                self.browser.close()
            except Exception:
                pass
            self._start(self._saved_login())
            self.note("BidPilot's browser had quit, so it started it again with your saved login.")

    def _need_window(self):
        """Filling in and sending use the page that's already open: if it's gone, stop before touching anything."""
        if self.state() != "ok" or self.page.url in ("", "about:blank"):
            raise WindowClosed("BidPilot's browser window was closed while it was working on this.")

    def session_state(self):
        return self.ctx.storage_state()

    def close(self):
        try:
            self.browser.close()
        finally:
            if self._own_pw:
                self._pw.stop()

    def is_logged_in(self, inbox_url):
        """Opens the inbox: True if Workana shows it, False if it asks to log in."""
        try:
            self.goto(inbox_url)
            return True
        except NotLoggedIn:
            return False

    # ---------- navigation helpers ----------
    def site_name(self):
        host = urlsplit(self.page.url).hostname or ""
        return next((s.name for s in SITES.values() if host.endswith(s.host)), "The site")

    def page_check(self, unreadable=None):
        """A warning sign on the open page, or None. If the page moves on while it's read, it's read again;
        `unreadable` is the answer when it can't be read at all."""
        for _ in range(3):
