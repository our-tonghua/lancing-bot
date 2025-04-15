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
