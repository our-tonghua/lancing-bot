"""What happened to your proposals: replies and hires, broken down so you can see what works."""
import json
from datetime import datetime, timedelta

from .sites import NAMES

SPEED = [(15, "Under 15 min"), (60, "15-60 min"), (360, "1-6 h"), (None, "Over 6 h")]
PRICE = [(0.34, "Low end of budget"), (0.67, "Middle of budget"), (None, "High end of budget")]
SOURCES = {"telegram": "Telegram feed", "search": "Saved searches", "manual": "Pasted by you",
           "freelancer": "Freelancer.com search", "freelas99": "99Freelas search"}
DIMENSIONS = [("category", "Kind of work"), ("speed", "How fast you bid"), ("price", "Price in the budget"),
              ("source", "Where the job came from"), ("platform", "Site"), ("language", "Language")]
MIN_SAMPLE = 5


def _dt(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d.astimezone().replace(tzinfo=None) if d.tzinfo else d


def _bucket(value, buckets):
    if value is None:
        return None
    for limit, label in buckets:
        if limit is None or value < limit:
            return label
    return None


def _row_keys(r):
    sent = _dt(r.get("sent_at"))
    posted = _dt(r.get("posted_at"))
    minutes = (sent - posted).total_seconds() / 60 if sent and posted and sent >= posted else None
    ev = {}
    try:
        ev = json.loads(r.get("evaluation") or "{}")
    except ValueError:
        pass
    pos = r.get("price_position")
    try:
        pos = float(pos) if pos not in (None, "") else None
    except ValueError:
        pos = None
    lang = (r.get("language") or ev.get("language") or "")[:2].lower()
    return {
        "category": r.get("category") or ev.get("category") or None,
        "speed": _bucket(minutes, SPEED),
        "price": _bucket(pos, PRICE),
        "source": SOURCES.get(r.get("source") or "", r.get("source") or None),
        "platform": NAMES.get(r.get("platform") or "workana", r.get("platform")),
        "language": lang or None,
    }


def _rates(sent, replied, hired):
    return {"sent": sent, "replied": replied, "hired": hired,
            "reply_rate": round(100 * replied / sent) if sent else None,
            "hire_rate": round(100 * hired / sent) if sent else None,
            "enough": sent >= MIN_SAMPLE}


def compute(store, days=90, tracking=True, now=None):
    now = now or datetime.now()
    since = (now - timedelta(days=days)).isoformat(timespec="seconds")
    rows = store.results_rows(since)
    total = {"sent": 0, "replied": 0, "hired": 0}
    groups = {k: {} for k, _ in DIMENSIONS}
    weeks = {}
    for r in rows:
        replied = r.get("outcome") in ("replied", "hired")
        hired = r.get("outcome") == "hired"
        total["sent"] += 1
        total["replied"] += replied
        total["hired"] += hired
        for dim, key in _row_keys(r).items():
            if key:
                g = groups[dim].setdefault(key, [0, 0, 0])
                g[0] += 1
                g[1] += replied
                g[2] += hired
        sent = _dt(r.get("sent_at")) or now
        monday = (sent - timedelta(days=sent.weekday())).date().isoformat()
        w = weeks.setdefault(monday, [0, 0, 0])
        w[0] += 1
        w[1] += replied
        w[2] += hired
    out_groups = []
    for dim, label in DIMENSIONS:
        items = [{"key": k, **_rates(*v)} for k, v in groups[dim].items()]
        items.sort(key=lambda x: (-x["sent"], x["key"]))
        out_groups.append({"dimension": dim, "label": label, "items": items})
    # every week in the range, so quiet weeks show as zero
    series, start = [], now - timedelta(days=days)
    monday = (start - timedelta(days=start.weekday())).date()
    while monday <= now.date():
        k = monday.isoformat()
        sent, replied, hired = weeks.get(k, [0, 0, 0])
        series.append({"week": k, "sent": sent, "replied": replied, "hired": hired})
        monday += timedelta(days=7)
    overall = _rates(total["sent"], total["replied"], total["hired"])
    return {"days": days, "tracking": tracking, "total": overall, "groups": out_groups, "weeks": series,
            "insights": insights(overall, out_groups)}


def insights(overall, groups):
    """Plain sentences about groups that clearly beat (or trail) your average. Needs enough proposals."""
    out = []
    base = overall.get("reply_rate")
    if not base or overall["sent"] < 3 * MIN_SAMPLE:
        return out
    for g in groups:
        ok = [i for i in g["items"] if i["enough"]]
        if len(ok) < 2:
            continue
        best = max(ok, key=lambda i: i["reply_rate"])
        worst = min(ok, key=lambda i: i["reply_rate"])
        if best["reply_rate"] >= base * 1.5 and best["reply_rate"] - base >= 8:
            out.append(f"{g['label']}: “{best['key']}” got an answer {best['reply_rate']}% of the time "
                       f"({best['replied']} of {best['sent']}), against {base}% overall.")
        if worst["sent"] >= 2 * MIN_SAMPLE and worst["reply_rate"] <= base * 0.5 and base - worst["reply_rate"] >= 8:
            out.append(f"{g['label']}: “{worst['key']}” got an answer only {worst['reply_rate']}% of the time "
                       f"({worst['replied']} of {worst['sent']}).")
    return out[:6]


def winning_examples(store, category=None, language=None, limit=2, max_chars=1400):
    """Proposals that got a reply, closest match first (same kind of work and language)."""
    since = (datetime.now() - timedelta(days=180)).isoformat(timespec="seconds")
    scored = []
    for r in store.results_rows(since):
        if r.get("outcome") not in ("replied", "hired"):
            continue
        try:
            text = json.loads(r.get("draft") or "{}").get("proposal_text", "")
        except ValueError:
            continue
        if not text:
            continue
        keys = _row_keys(r)
        score = (2 if r.get("outcome") == "hired" else 1) + (2 if category and keys["category"] == category else 0) \
            + (3 if language and keys["language"] == (language or "")[:2].lower() else 0)
        scored.append((score, r["id"], text[:max_chars]))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return [t for _, _, t in scored[:limit]]

