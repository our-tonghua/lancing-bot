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
            try:
                return safety_check(self.page.evaluate(PAGE_SIGNALS_JS))
            except Exception:
                try:
                    self.page.wait_for_timeout(700)
                except Exception:
                    break
        return unreadable

    def _settle(self):
        try:
            self.page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        pause(1.5, 3.5)

    def goto(self, url):
        self._ensure_window()
        self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        watch = getattr(self.cfg, "safety", {}).get("auto_pause", True)
        found = self.page_check() if watch else None
        if not (found and found[0] == "captcha"):
            self._settle()
            found = self.page_check() if watch else None
        if found and found[0] == "captcha":
            # Cloudflare's check often passes by itself after a few seconds: it gets that chance before you're asked
            end = time.time() + CHECK_CLEARS_IN
            while found and found[0] == "captcha" and time.time() < end:
                self.page.wait_for_timeout(1500)
                found = self.page_check(unreadable=found)
            if not found:
                self._settle()
                found = self.page_check()
        if "/login" in self.page.url or "/signin" in self.page.url or "/entrar" in self.page.url:
            raise NotLoggedIn(f"{self.site_name()} asked to log in. Log in again from the dashboard.")
        if found:
            raise AttentionNeeded(found[0], f"{self.site_name()} shows {found[1]}", self.page.url)

    def text(self, limit=15000):
        t = self.page.evaluate("() => (document.querySelector('main') || document.body).innerText")
        return re.sub(r"\n{3,}", "\n\n", t or "")[:limit]

    def body_text(self, limit=60000):
        """All visible text on the page, side panels included (where account widgets live)."""
        t = self.page.evaluate("() => document.body ? document.body.innerText : ''")
        return re.sub(r"\n{3,}", "\n\n", t or "")[:limit]

    def profile_links(self):
        """Links to Workana freelancer profiles on this page, most frequent first."""
        return self.page.evaluate(PROFILE_LINKS_JS) or []

    def outside_links(self):
        """Links on this page that leave Workana."""
        return self.page.evaluate(OUTSIDE_LINKS_JS) or []

    def screenshot(self, name):
        """A picture for your alerts. None if it can't be taken (e.g. the window was just closed):
        a missing picture never fails a proposal."""
        path = self.shots / f"{name}.png"
        try:
            if self.page.is_closed() or self._crashed:
                return None
            self.page.screenshot(path=str(path), full_page=True)
            return str(path)
        except Exception as e:
            log.warning("No screenshot (%s): %s", name, str(e).splitlines()[0][:160])
            return None

    # ---------- pages ----------
    def login(self, site=WORKANA):
        self.page.goto(site.login_url)
        input(f"\nLog in to {site.name} in the browser window (including any 2FA). Then press Enter here... ")
        print("Logged in.")

    def list_projects(self, search_url, site=WORKANA):
        """Returns [(slug, absolute_url)] in page order."""
        self.goto(search_url)
        hrefs = self.page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))")
        out, seen = [], set()
        for h in hrefs:
            j = path_matches(site, h or "", self.page.url)
            if j and j[0] not in seen:
                seen.add(j[0])
                out.append(j)
        return out

    def read_project(self, url, site=WORKANA):
        """Returns (page_text, bid_url or None)."""
        self.goto(url)
        bid = None
        for h in self.page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))"):
            if h and site.bid_link_hint and site.bid_link_hint in h:
                bid = urljoin(self.page.url, h)
                break
        if not bid:
            for a in self.page.query_selector_all("a, button"):
                try:
                    label = (a.inner_text() or "").strip().lower()
                except Exception:
                    continue
                if any(w in label for w in site.bid_words):
                    href = a.get_attribute("href")
                    bid = urljoin(self.page.url, href) if href and not href.startswith("#") else "click:" + url
                    break
        return self.text(), bid

    def open_form(self, bid_url, site=WORKANA):
        if bid_url.startswith("click:"):
            self.goto(bid_url[6:])
            for a in self.page.query_selector_all("a, button"):
                label = (a.inner_text() or "").strip().lower()
                if any(w in label for w in site.bid_words):
                    a.click()
                    break
            pause(2, 4)
        else:
            self.goto(bid_url)
        form = self.page.evaluate(COLLECT_FIELDS_JS)
        if not any(f["kind"] in ("textarea", "richtext") for f in form["fields"]):
            raise RuntimeError("No proposal text box found on the bid page "
                               "(project closed, no bids left, or Workana changed the page).")
        return form

    def fill(self, form, values):
        self._need_window()
        kinds = {f["idx"]: f["kind"] for f in form["fields"]}
        for item in values:
            idx, value = item["idx"], str(item["value"])
            kind = kinds.get(idx)
            if kind in (None, "button"):
                continue
            el = self.page.locator(f'[data-wbot-idx="{idx}"]')
            try:
                el.scroll_into_view_if_needed(timeout=5000)
                if kind == "select":
                    try:
                        el.select_option(value=value)
                    except Exception:
                        el.select_option(label=value)
                elif kind in ("checkbox", "radio"):
                    want = value.lower() in ("true", "1", "yes")
                    if want != el.is_checked():
                        el.check(force=True) if want else el.uncheck(force=True)
                elif kind == "richtext":
                    el.click()
                    self.page.keyboard.press("Control+A")
                    self.page.keyboard.insert_text(value)
                else:
                    el.fill(value)
            except Exception as e:
                if self.state() != "ok":
                    raise WindowClosed("BidPilot's browser window was closed while it filled in the form.") from e
                raise RuntimeError(f"Could not fill field {idx} ({kind}): {e}")
            pause(0.4, 1.2)

    def submit(self, form, submit_idx=None):
        """Clicks the send button. Returns (ok, message). Raises WindowClosed if the window is gone
        before the click (nothing was sent, so it's safe to try again)."""
        self._need_window()
        buttons = [f for f in form["fields"] if f["kind"] == "button"]
        target = next((b for b in buttons if b["idx"] == submit_idx), None)
        if not target:
            words = ["send", "enviar", "submit", "place bid", "postular", "publicar", "proposal", "propuesta",
                     "proposta"]
            target = next((b for b in reversed(buttons) if any(w in b["label"].lower() for w in words)), None)
        if not target:
            return False, "Could not identify the send button."
        before = self.page.url
        self.page.locator(f'[data-wbot-idx="{target["idx"]}"]').click()
        try:
            self.page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        pause(2, 4)
        if self.state() != "ok":
            return False, ("BidPilot's browser window was closed right after it clicked Send, so it couldn't check that "
                           "the proposal went out. Look at the project on Workana before sending it again.")
        still_there = self.page.locator("[data-wbot-idx]").count() > 0 and self.page.url == before
        if still_there:
            errs = self.page.evaluate(
                "() => [...document.querySelectorAll('.error, .has-error, .alert-danger, [role=alert], "
                ".invalid-feedback')].map(e => e.innerText.trim()).filter(Boolean).join(' | ')")
            return False, "Form is still on screen after clicking send. " + (errs or "No error message found.")
        return True, f"Sent (now at {self.page.url})"

    def inbox_text(self, url):
        self.goto(url)
        return self.text(6000)

    # ---------- client conversations ----------
    def list_conversations(self, inbox_url, pattern):
        """[{url, preview}] for the conversations listed in the Workana inbox."""
        self.goto(inbox_url)
        return self.page.evaluate(LIST_CONVERSATIONS_JS, pattern)

    def read_thread(self, url, limit=9000):
        """(text, project slugs linked on the page). The newest messages are at the end, so keep the end."""
        self.goto(url)
        t = self.text(200000)
        hrefs = self.page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))")
        slugs = []
        for h in hrefs:
            m = JOB_RE.search(h or "")
            if m and "/jobs" not in (h or "").split("?")[0] and m.group(1) not in slugs:
                slugs.append(m.group(1))
        return t[-limit:], slugs

    def fill_message(self, text):
        """Type the reply into the conversation's message box (without sending). Returns box info."""
        self._need_window()
        try:
            info = self.page.evaluate(MESSAGE_BOX_JS)
            if not info.get("box"):
                raise RuntimeError("No message box found in this conversation (Workana may have changed the page).")
            box = self.page.locator('[data-wbot-reply="box"]')
            box.scroll_into_view_if_needed(timeout=5000)
            if info["kind"] == "textarea":
                box.fill(text)
            else:
                box.click()
                self.page.keyboard.press("Control+A")
                self.page.keyboard.insert_text(text)
        except Exception as e:
            if self.state() != "ok":
                raise WindowClosed("BidPilot's browser window was closed while it typed the reply.") from e
            raise
        pause(0.8, 2.0)
        return info

    def type_message(self, text, keys):
        """Types the reply into the box a few characters at a time, at the pace of `keys` ([[chunk, wait_ms]]).
        Returns the box info, or None if the box doesn't hold the whole reply afterwards (then it's pasted)."""
        self._need_window()
        start = self.page.url
        try:
            info = self.page.evaluate(TYPE_START_JS)
            if not info.get("box"):
                raise RuntimeError("No message box found in this conversation (Workana may have changed the page).")
            self.page.locator('[data-wbot-reply="box"]').scroll_into_view_if_needed(timeout=5000)
            for chunk, wait in keys:
                if wait:
                    time.sleep(min(wait, 5000) / 1000)
                if not self.page.evaluate(TYPE_MORE_JS, chunk):
                    return None
            box = self.page.locator('[data-wbot-reply="box"]')
            typed = box.input_value() if info.get("kind") == "textarea" else box.inner_text()
        except Exception as e:
            if self.state() != "ok":
                raise WindowClosed("BidPilot's browser window was closed while it typed the reply.") from e
            if not same_page(self.page.url, start):
                return None                     # the page changed under it (send_message stops there)
            raise
        if not same_words(typed, text):
            return None
        pause(0.6, 1.4)
        return info

    def send_message(self, text, send_with_enter=False, keys=None, expect=None):
        """Type and send a reply in the open conversation (like a person, at the pace of `keys`, if given).
        expect: the conversation's address when BidPilot read it; the message is only sent there.
        Returns (ok, message)."""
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
            self.page.locator('[data-wbot-reply="send"]').click()
        elif send_with_enter:
            self.page.locator('[data-wbot-reply="box"]').press("Enter")
        else:
            return False, ("Couldn't find the Send button. If Enter sends messages on Workana, turn on "
                           "“Press Enter to send” in Settings, Replies to clients.")
        try:
            self.page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        pause(2, 3.5)
        snippet = re.sub(r"\s+", " ", text)[:40].lower()
        page_text = re.sub(r"\s+", " ", self.text(200000)).lower()
        box = self.page.locator('[data-wbot-reply="box"]')
        cleared = False
        try:
            if box.count():
                v = box.input_value() if info["kind"] == "textarea" else box.inner_text()
                cleared = not v.strip()
            else:
                cleared = True  # the form was replaced or the page changed
        except Exception:
            cleared = True
        if cleared or snippet in page_text or self.page.url != before:
            return True, "Sent"
        return False, "The message is still in the box after clicking Send; Workana may have refused it."


def migrate_old_profile(channel=None):
    """Earlier versions kept the Workana login in an unencrypted .browser-profile folder.
    Read its cookies (so you don't have to log in again), then delete the folder."""
    old = DATA / ".browser-profile"
    if not old.exists():
        return None
    import shutil
    state = None
    print("Moving your Workana login from the old unencrypted .browser-profile folder into the vault...")
    try:
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(str(old), headless=True, channel=channel)
            state = ctx.storage_state()
            ctx.close()
    except Exception as e:
        print(f"Couldn't read it ({e}). You'll need to run `python -m bot login` again.")
    shutil.rmtree(old, ignore_errors=True)
    print("Old folder deleted.")
    return state if state and state.get("cookies") else None

