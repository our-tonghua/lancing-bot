"""Watches your mailbox (IMAP) for Workana emails and returns the new ones.

Messages are read with BODY.PEEK, so they stay unread in your mail app.
"""
import email
import imaplib
import logging
import re
from email.header import decode_header, make_header

log = logging.getLogger("mail")


def _plain_text(msg):
    parts = msg.walk() if msg.is_multipart() else [msg]
    html = ""
    for p in parts:
        ctype = p.get_content_type()
        if p.get_content_disposition() == "attachment":
            continue
        payload = p.get_payload(decode=True)
        if not payload:
            continue
        text = payload.decode(p.get_content_charset() or "utf-8", errors="replace")
        if ctype == "text/plain":
            return text
        if ctype == "text/html" and not html:
            html = re.sub(r"<(script|style).*?</\1>", " ", text, flags=re.S | re.I)
            html = re.sub(r"<[^>]+>", " ", html)
    return html


class MailWatch:
    def __init__(self, cfg, password, store):
        self.cfg = cfg
        self.password = password
        self.store = store
        self.enabled = bool(cfg.get("enabled"))
        if self.enabled and not password:
            raise SystemExit("email.enabled is true but email_app_password isn't set. Add it with: python -m bot keys")

    @staticmethod
    def _max_uid(m):
        _, data = m.uid("search", None, "UID *")
        uids = data[0].split()
        return int(uids[-1]) if uids else 0

    def check(self):
        """Returns list of dicts: from, subject, snippet."""
        if not self.enabled:
            return []
        out = []
        try:
            m = imaplib.IMAP4_SSL(self.cfg.get("imap_host", "imap.gmail.com"))
            m.login(self.cfg["username"], self.password)
            m.select("INBOX", readonly=True)
            last = int(self.store.kv_get("mail_last_uid", "0"))
            if last == 0:  # first run: start from now, don't replay old mail
                self.store.kv_set("mail_last_uid", str(self._max_uid(m) or 1))
                m.logout()
                return []
            top = self._max_uid(m)
            _, data = m.uid("search", None, f"UID {last + 1}:{max(top, last + 1)}", f'FROM "{self.cfg.get("from_contains", "workana")}"')
            for uid in data[0].split():
                if int(uid) <= last:
                    continue
                _, msg_data = m.uid("fetch", uid, "(BODY.PEEK[])")
                msg = email.message_from_bytes(msg_data[0][1])
                body = re.sub(r"\s+", " ", _plain_text(msg)).strip()
                out.append({
                    "from": str(make_header(decode_header(msg.get("From", "")))),
                    "subject": str(make_header(decode_header(msg.get("Subject", "")))),
                    "snippet": body[:500],
                })
                last = max(last, int(uid))
            last = max(last, top)  # also skip past non-Workana mail
            self.store.kv_set("mail_last_uid", str(last))
            m.logout()
        except Exception as e:
            log.warning("Email check failed: %s", e)
        return out

