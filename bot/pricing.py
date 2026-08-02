"""Price suggestions for proposals.

The suggestion is advice for Claude (it still follows your profile's pricing rules and the client's listing):
  * where in the client's budget to land: your strategy, or what got replies before ("auto")
  * what the work is worth at your hourly rate (estimated hours x rate)
  * never below your minimum project price, never above the client's budget
"""
import math
import statistics

STRATEGY_POSITION = {"competitive": 0.25, "balanced": 0.5, "premium": 0.85}
STRATEGIES = ("auto", "competitive", "balanced", "premium")


def nice(x):
    """Round to a price a person would write: 5s under 100, 10s under 1000, then 50s."""
    if x is None:
        return None
    step = 5 if x < 100 else 10 if x < 1000 else 50
    return max(step, int(math.floor(x / step + 0.5)) * step)


def position(strategy, learned=None, bids=None):
    """0 = bottom of the client's budget, 1 = top."""
    if strategy in STRATEGY_POSITION:
        return STRATEGY_POSITION[strategy]
    pos = learned if learned is not None else 0.5
    if bids is not None:  # many competitors: price a bit lower; few: a bit higher
        pos += -0.15 if bids >= 25 else -0.05 if bids >= 10 else 0.1 if bids <= 3 else 0
    return min(0.95, max(0.05, pos))


def _num(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


def suggest(ev, pricing, learned=None):
    """Returns (note for Claude, details dict). details["target"] is a USD price or None."""
    lo, hi = _num(ev.get("budget_min_usd")), _num(ev.get("budget_max_usd"))
    if lo and hi and lo > hi:
        lo, hi = hi, lo
    kind = ev.get("budget_type") or "unknown"
    rate, floor = _num(pricing.get("hourly_rate_usd")), _num(pricing.get("min_project_usd"))
    hours = _num(ev.get("estimated_hours"))
    strategy = pricing.get("strategy") or "auto"
    pos = position(strategy, learned, ev.get("existing_bids"))
    lines, target, value = [], None, None
    why = (f"{strategy} strategy" if strategy != "auto" else
           "what got replies before" if learned is not None else "the middle of the budget")

    if kind == "hourly":
        base = lo + pos * (hi - lo) if lo and hi else None
        target = rate or base or lo or hi
        if rate and hi and rate > hi:
            target = hi
            lines.append(f"Your rate (${rate:g}/h) is above this client's range (up to ${hi:g}/h): offer ${hi:g}/h "
                         "only if the project is worth it, and say what that rate covers.")
        elif rate and lo and rate < lo:
            target = base or lo
        if target:
            lines.insert(0, f"Suggested rate: ${nice(target)}/h" + (f" (client's range ${lo:g}-${hi:g}/h)" if lo and hi else ""))
    else:
        if hours and rate:
            value = hours * rate
        if lo and hi:
            target = lo + pos * (hi - lo)
        elif lo:          # open-ended ("over $3,000")
            target = lo * (1 + 0.3 * pos)
        elif hi:          # "up to $500"
            target = hi * (0.6 + 0.4 * pos)
        if value:
            if target is None:
                target = value
            elif hi and value > hi * 1.15:
                lines.append(f"At your rate the work is worth about ${nice(value)} (~{hours:g} h), above the "
                             f"budget's top (${hi:g}). Offer the top of the budget and keep the scope tight, or "
                             "explain the value.")
                target = hi
            else:
                target = max(target, value * 0.8)  # don't underprice your own time by much
        if floor and target is not None and target < floor:
            target = floor
            if hi and floor > hi:
                lines.append(f"Your minimum project price (${floor:g}) is above this budget.")
        elif floor and target is None:
            target = floor
        if hi and target is not None:
            target = min(target, hi)
        if target is not None:
            rng = f" (budget ${lo:g}-${hi:g})" if lo and hi else f" (budget up to ${hi:g})" if hi else \
                  f" (budget from ${lo:g})" if lo else " (no budget shown)"
            lines.insert(0, f"Suggested price: about ${nice(target)}{rng}, based on {why}"
                            + (f" and about {hours:g} h of work" if hours else "") + ".")
    if target is None:
        return "", {"target": None, "position": pos}
    lines.append("Use it unless the listing gives a clear reason not to. Never go above the client's budget.")
    return "\n".join(lines), {"target": nice(target), "position": pos, "value": nice(value) if value else None}


def price_position(price, ev):
    """Where a price sits in the client's budget: 0 = bottom, 1 = top; None if unknown."""
    lo, hi, p = _num(ev.get("budget_min_usd")), _num(ev.get("budget_max_usd")), _num(price)
    if not (lo and hi and p) or hi <= lo:
        return None
    return round(min(1.0, max(0.0, (p - lo) / (hi - lo))), 2)


def learned_position(rows, minimum=5):
    """Median budget position of proposals that got a reply; None until there are enough of them."""
    pos = [float(r["price_position"]) for r in rows
           if r.get("outcome") in ("replied", "hired") and r.get("price_position") not in (None, "")]
    return round(statistics.median(pos), 2) if len(pos) >= minimum else None


# ---------- near-duplicate proposals ----------
def _shingles(text, n=4):
    words = [w for w in "".join(c.lower() if c.isalnum() else " " for c in text or "").split() if w]
    return {" ".join(words[i:i + n]) for i in range(max(0, len(words) - n + 1))}


def similarity(a, b):
    """Share of 4-word sequences the shorter text has in common with the other (0..1)."""
    sa, sb = _shingles(a), _shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / min(len(sa), len(sb))


def most_similar(text, others):
    """(score, id, title) of the closest earlier proposal, or (0, None, None)."""
    best = (0.0, None, None)
    for pid, title, other in others:
        s = similarity(text, other)
        if s > best[0]:
            best = (s, pid, title)
    return best

