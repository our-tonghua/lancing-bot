"""Optional rewording step through a humanizer API.

HumanizeAI.pro (keys starting hai_) works with just its API key: BidPilot knows its API (a task is submitted, then
its result fetched). Any other service is set up in Settings, Humanizer (endpoint, key header, field names).

Safety net: humanizers paraphrase, and can drop things the client explicitly asked for
(a keyword, a price, a link). After rewording, the bot checks that every `must_keep`
string and every number is still there. If not, it keeps the original Claude text.
"""
import logging
import re
import time

import requests

log = logging.getLogger("humanizer")

# HumanizeAI.pro (https://humanizeai.pro/the-api): POST the text to /v1/ with an x-api-key header, get a task id,
# then GET /v1/?id=TASK_ID until the result is there. Texts need more than 30 words.
HUMANIZEAI_PRO_URL = "https://api.humanizeai.pro/v1/"
HUMANIZEAI_PRO_MIN_WORDS = 31
SERVICES = {"humanizeai_pro": "HumanizeAI.pro", "custom": "your humanizer"}
# where services put things (the first non-empty one wins)
TEXT_KEYS = ("output", "humanized_text", "humanizedText", "humanized", "result", "rewritten_text", "rewritten",
             "paraphrased", "content", "text")
ID_KEYS = ("id", "task_id", "taskId", "task", "job_id", "jobId", "request_id", "requestId")
PENDING = {"pending", "queued", "processing", "in_progress", "in progress", "running", "started", "waiting",
           "submitted", "created", "accepted", "working"}
FAILED = {"failed", "error", "errored", "cancelled", "canceled", "rejected", "expired"}


def _dig(obj, path):
    for part in path.split("."):
        if isinstance(obj, list):
            obj = obj[int(part)]
        else:
            obj = obj.get(part) if isinstance(obj, dict) else None
        if obj is None:
            return None
    return obj


def service_for(cfg, key):
    """Which service the key belongs to: "humanizeai_pro" or "custom". With "auto", HumanizeAI.pro keys (hai_...)
    and its address are recognized."""
    s = (cfg or {}).get("service") or "auto"
    if s in SERVICES:
        return s
    if (key or "").startswith("hai_") or "humanizeai.pro" in ((cfg or {}).get("url") or ""):
        return "humanizeai_pro"
    return "custom"


def _same(a, b):
    return re.sub(r"\s+", " ", a or "").strip() == re.sub(r"\s+", " ", b or "").strip()


def find_text(data, original=""):
    """The rewritten text in a service's answer (wherever it is), never just the original echoed back."""
    if isinstance(data, str):
        return data.strip() if data.strip() and not _same(data, original) else None
    if isinstance(data, list):
        for x in data:
            t = find_text(x, original)
            if t:
                return t
        return None
    if not isinstance(data, dict):
        return None
    for k in TEXT_KEYS:
        v = data.get(k)
        if isinstance(v, str) and v.strip() and not _same(v, original):
            return v.strip()
    for k in ("data", "result", "results", "output", "response", "task", "choices", "message"):
        v = data.get(k)
        if isinstance(v, (dict, list)):
            t = find_text(v, original)
            if t:
                return t
    return None


def find_id(data):
    if isinstance(data, dict):
        for k in ID_KEYS:
            v = data.get(k)
            if isinstance(v, (str, int)) and str(v).strip() and not isinstance(v, bool):
                return str(v).strip()
        for k in ("data", "result", "task"):
            if isinstance(data.get(k), dict):
                t = find_id(data[k])
                if t:
                    return t
    if isinstance(data, (str, int)) and not isinstance(data, bool) and str(data).strip():
        return str(data).strip()
    return None


def find_status(data):
    if isinstance(data, dict):
        for k in ("status", "state", "task_status", "taskStatus"):
            v = data.get(k)
            if isinstance(v, str):
                return v.strip().lower()
        for k in ("data", "result", "task"):
            if isinstance(data.get(k), dict):
                s = find_status(data[k])
                if s:
                    return s
    return ""


class HumanizerError(RuntimeError):
    pass


PT_WORDS = {"não", "você", "vocês", "obrigado", "obrigada", "olá", "oi", "para", "com", "uma", "está", "estou",
            "projeto", "também", "então", "mais", "muito", "posso", "sobre", "isso", "seu", "sua", "meu", "minha",
            "fico", "trabalho", "prazo", "orçamento", "dúvida", "dúvidas", "podemos", "vamos", "aqui", "agora"}
EN_WORDS = {"the", "and", "you", "your", "for", "with", "this", "that", "is", "are", "thanks", "thank", "can",
            "will", "project", "we", "of", "it", "my", "be", "have", "would", "happy", "please", "let", "know"}


def guess_lang(text):
    """Rough check between Portuguese and English (enough to catch a humanizer that translated)."""
    words = re.findall(r"[a-zà-ÿ]+", (text or "").lower())
    pt = sum(w in PT_WORDS for w in words) + sum(w.endswith(("ção", "ções", "ões")) for w in words)
    en = sum(w in EN_WORDS for w in words)
    if pt >= 2 and pt > 1.3 * en:
        return "pt"
    if en >= 2 and en > 1.3 * pt:
        return "en"
    return "unknown"


class Humanizer:
    def __init__(self, cfg: dict, api_key: str = ""):
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enabled"))
        self.key = (api_key or "").strip()
        self.service = service_for(cfg, self.key)
        self.url = cfg.get("url", "")
        self.auth_header = cfg.get("auth_header", "Authorization")
        self.auth_prefix = cfg.get("auth_prefix", "Bearer ")
        self.text_field = cfg.get("text_field", "text")
        self.extra_body = cfg.get("extra_body", {}) or {}
        self.output_path = cfg.get("output_path", "output")
        self.min_chars = int(cfg.get("min_chars", 150))
        self.min_words = 0
        self.wait_seconds = float(cfg.get("wait_seconds", 150))
        if self.service == "humanizeai_pro":
            self.url = HUMANIZEAI_PRO_URL
            self.min_words = HUMANIZEAI_PRO_MIN_WORDS
        self.name = SERVICES.get(self.service, "your humanizer")
        self.problem = ""
        if self.enabled and not (self.url and self.key):
            # Don't stop BidPilot over this: use Claude's text as is until the humanizer is set up.
            missing = [m for m, ok in (("endpoint URL (Settings, Humanizer)", self.url),
                                       ("API key (Settings, Humanizer)", self.key)) if not ok]
            self.problem = (f"The humanizer is on, but its {' and '.join(missing)} {'are' if len(missing) > 1 else 'is'} "
                            "missing, so Claude's text is used as is.")
            self.enabled = False

    # ---------- the services ----------
    def _call(self, text):
        if self.service == "humanizeai_pro":
            return self._call_humanizeai_pro(text)
        headers = {"Content-Type": "application/json", self.auth_header: f"{self.auth_prefix}{self.key}"}
        body = {self.text_field: text, **self.extra_body}
        r = requests.post(self.url, json=body, headers=headers, timeout=120)
        self._raise_for(r)
        out = _dig(r.json(), self.output_path)
        if not isinstance(out, str) or not out.strip():
            raise HumanizerError(f"No text at '{self.output_path}' in the humanizer's answer: {r.text[:300]}")
        return out.strip()

    def _raise_for(self, r):
        if r.status_code < 400:
            return
        try:
            j = r.json()
            msg = j.get("message") or j.get("error") or j.get("detail") or r.text
            if isinstance(msg, dict):
                msg = msg.get("message") or str(msg)
        except ValueError:
            msg = r.text
        msg = re.sub(r"\s+", " ", str(msg))[:240]
        why = {401: f"{self.name} didn't accept the API key", 403: f"{self.name} refused the API key (or it has no access to the API)",
               402: f"{self.name} says there are no credits left", 429: f"{self.name} says there are too many requests right now"}
        raise HumanizerError(f"{why.get(r.status_code, f'{self.name} answered {r.status_code}')}: {msg}")

    def _call_humanizeai_pro(self, text):
        """Submit the text as a task, then fetch the result until it's done."""
        headers = {"x-api-key": self.key, "Content-Type": "application/json", "Accept": "application/json"}
        r = requests.post(self.url, json={"text": text}, headers=headers, timeout=60)
        self._raise_for(r)
        try:
            data = r.json()
        except ValueError:
            data = r.text
        if isinstance(data, str):           # a bare answer: a task id, or the text itself
            bare = data.strip().strip('"')
            if bare and not re.search(r"\s", bare) and len(bare) <= 100:
                data = {"id": bare}
            elif bare:
                return bare
        out = find_text(data, text) if find_status(data) not in PENDING else None
        if out and not find_id(data if isinstance(data, dict) else {}):
            return out                      # answered right away
        tid = find_id(data)
        if not tid:
            if out:
                return out
            raise HumanizerError(f"{self.name} didn't return a task id: {str(data)[:300]}")
        end, delay = time.time() + self.wait_seconds, 2.0
        while time.time() < end:
            time.sleep(delay)
            delay = min(delay + 1.0, 6.0)
            g = requests.get(self.url, params={"id": tid}, headers=headers, timeout=60)
            if g.status_code in (202, 204):
                continue                    # still working
            self._raise_for(g)
            try:
                d = g.json()
            except ValueError:
                d = g.text
            st = find_status(d)
            if st in FAILED:
                raise HumanizerError(f"{self.name} couldn't humanize the text: {str(d)[:300]}")
            if st in PENDING:
                continue
            out = find_text(d, text)
            if out:
                return out
            if st in ("done", "completed", "complete", "success", "succeeded", "finished"):
                raise HumanizerError(f"{self.name} finished but sent no text back: {str(d)[:300]}")
        raise HumanizerError(f"{self.name} didn't finish within {int(self.wait_seconds)} seconds")

    # ---------- checks ----------
    @staticmethod
    def problems(original, rewritten, must_keep):
        """Return what the rewrite lost (empty list = safe to use)."""
        lost = [s for s in must_keep
                if s and s.lower() in original.lower() and s.lower() not in rewritten.lower()]
        nums = lambda t: set(re.findall(r"\d+(?:[.,]\d+)?", t))
        lost += [f"number {n}" for n in nums(original) - nums(rewritten)]
        if len(rewritten) < 0.6 * len(original):
            lost.append("text got much shorter")
        return lost

    def humanize(self, text, must_keep, language=None, min_chars=None):
        """Returns (text_to_use, note). language: "pt"/"en" -> the rewrite must stay in it."""
        if not self.enabled or len(text) < (self.min_chars if min_chars is None else min_chars):
            return text, ""
        if self.min_words and len(re.findall(r"\S+", text)) < self.min_words:
            return text, ""                 # (too short for this service)
        try:
            new = self._call(text)
        except Exception as e:
            log.warning("Humanizer failed, using original text: %s", e)
            return text, f"humanizer failed ({e}); original text used"
        if language in ("pt", "en"):
            got = guess_lang(new)
            if got not in (language, "unknown"):
                return text, f"humanizer changed the language to {got}; original text used"
        lost = self.problems(text, new, must_keep)
        if lost:
            return text, "humanizer output dropped " + ", ".join(lost[:5]) + "; original text used"
        return new, "humanized"

    def test(self, sample):
        """Settings, Test the humanizer: (ok, rewritten text or the reason, seconds)."""
        if not self.key:
            return False, "Add your humanizer API key first.", 0
        if not self.url:
            return False, "Add the endpoint URL first (or use a HumanizeAI.pro key).", 0
        t0 = time.time()
        try:
            return True, self._call(sample), round(time.time() - t0, 1)
        except Exception as e:
            return False, str(e), round(time.time() - t0, 1)

