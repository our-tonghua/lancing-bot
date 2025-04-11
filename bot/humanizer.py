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
