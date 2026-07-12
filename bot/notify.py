import json
import logging

import requests

log = logging.getLogger("notify")


class Telegram:
    """Sends messages to your Telegram chat. Falls back to the console if not configured."""

    def __init__(self, token, chat_id):
        self.token = token
        self.chat_id = chat_id
        self.enabled = bool(token and chat_id)
        self.base = f"https://api.telegram.org/bot{token}"

    def send(self, text, buttons=None, photo=None):
        print(f"\n[notify] {text}\n")
        if not self.enabled:
            return
        try:
            markup = None
            if buttons:
                markup = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]}
            if photo:
                data = {"chat_id": self.chat_id, "caption": text[:1000]}
                if markup:
                    data["reply_markup"] = json.dumps(markup)
                with open(photo, "rb") as f:
                    requests.post(f"{self.base}/sendPhoto", data=data, files={"photo": f}, timeout=30)
                if len(text) > 1000:
                    self._send_text(text[1000:])
            else:
                self._send_text(text, markup)
        except Exception as e:  # never let notifications crash the bot
            log.warning("Telegram send failed: %s", e)

    def _send_text(self, text, markup=None):
        for i in range(0, len(text), 4000):
            payload = {"chat_id": self.chat_id, "text": text[i:i + 4000], "disable_web_page_preview": True}
            if markup and i + 4000 >= len(text):
                payload["reply_markup"] = markup
            requests.post(f"{self.base}/sendMessage", json=payload, timeout=30)

    def updates(self, offset):
        """Returns (new_offset, list of (kind, data, callback_id))."""
        if not self.enabled:
            return offset, []
        try:
            r = requests.get(f"{self.base}/getUpdates", params={"offset": offset, "timeout": 0}, timeout=15)
            items = r.json().get("result", [])
        except Exception as e:
            log.warning("Telegram getUpdates failed: %s", e)
            return offset, []
        out = []
        for u in items:
            offset = u["update_id"] + 1
            if "callback_query" in u:
                cq = u["callback_query"]
                if str(cq["message"]["chat"]["id"]) == self.chat_id:
                    out.append(("button", cq.get("data", ""), cq["id"]))
            elif "message" in u and str(u["message"]["chat"]["id"]) == self.chat_id:
                out.append(("text", u["message"].get("text", ""), None))
        return offset, out

    def ack(self, callback_id, text=""):
        if self.enabled and callback_id:
            try:
                requests.post(f"{self.base}/answerCallbackQuery",
                              json={"callback_query_id": callback_id, "text": text}, timeout=15)
            except Exception:
                pass

