"""Freelancer.com through its official API (no browser): find projects, read the client's record, place bids,
and see when a bid is awarded.

Endpoints and parameter names follow Freelancer's official Python SDK (freelancersdk 0.1.20):
  GET  projects/0.1/projects/active/   search      GET  projects/0.1/bids/   your bids
  POST projects/0.1/bids/              place a bid  GET  users/0.1/self/      who the token belongs to
Response fields that aren't in the SDK (award status, client reputation) are read defensively.
"""
import logging
import re
import time
from datetime import datetime, timezone

import requests

log = logging.getLogger("freelancer")
SITE = "https://www.freelancer.com"
ERRORS = {
    401: "Freelancer.com didn't accept the access token. Check it in Keys & security.",
    403: "Freelancer.com refused: the token may lack the permission to place bids, or this project doesn't accept "
         "your bids (skills, membership or region).",
    429: "Freelancer.com says too many requests; BidPilot slows down.",
}


class FreelancerError(Exception):
    def __init__(self, message, code=None, status=None):
        super().__init__(message)
        self.code, self.status = code, status


class FreelancerAPI:
    def __init__(self, token, base="https://www.freelancer.com/api", timeout=30):
        if not token:
            raise FreelancerError("Add your Freelancer.com access token in Keys & security.")
        self.token, self.base, self.timeout = token, base.rstrip("/"), timeout
        self._self = None

    def _req(self, method, path, params=None, body=None):
        url = f"{self.base}/{path}"
        headers = {"Freelancer-OAuth-V1": self.token, "Accept": "application/json"}
        try:
            r = requests.request(method, url, params=params, json=body, headers=headers, timeout=self.timeout)
        except requests.RequestException as e:
            raise FreelancerError(f"Couldn't reach Freelancer.com: {e}")
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400 or data.get("status") == "error":
            msg = data.get("message") or ERRORS.get(r.status_code) or f"Freelancer.com answered HTTP {r.status_code}"
            raise FreelancerError(msg, data.get("error_code"), r.status_code)
        return data.get("result") or {}

    # ---------- who am I ----------
    def me(self):
        if self._self is None:
            self._self = self._req("GET", "users/0.1/self/")
        return self._self

    # ---------- projects ----------
    def search(self, query="", project_types=(), min_avg_price=0, jobs=(), limit=20, since=None):
        params = [("limit", int(limit)), ("full_description", "true"), ("job_details", "true"),
                  ("user_details", "true"), ("user_employer_reputation", "true"), ("user_status", "true"),
                  ("user_country_details", "true"), ("sort_field", "time_updated")]
        if query:
            params.append(("query", query))
        for t in project_types or ():
            params.append(("project_types[]", t))
        for j in jobs or ():
            params.append(("jobs[]", int(j)))
        if min_avg_price:
            params.append(("min_avg_price", float(min_avg_price)))
        if since:
            params.append(("from_time", int(since)))
        res = self._req("GET", "projects/0.1/projects/active/", params=params)
        users = res.get("users") or {}
        out = []
        for p in res.get("projects") or []:
            owner = users.get(str(p.get("owner_id"))) or users.get(p.get("owner_id")) or {}
            out.append(normalize(p, owner))
        return out

    def place_bid(self, project_id, amount, period, description, milestone_percentage=100):
        body = {"project_id": int(project_id), "bidder_id": int(self.me()["id"]), "amount": float(amount),
                "period": int(period), "milestone_percentage": int(milestone_percentage),
                "description": description}
        return self._req("POST", "projects/0.1/bids/", body=body)

    def project_by_url(self, url):
        """A project from its link (https://www.freelancer.com/projects/<seo_url>)."""
        m = re.search(r"freelancer\.[a-z.]+/projects/([^?#]+?)/?(?:[?#]|$)", url or "")
        if not m:
            raise FreelancerError("That isn't a Freelancer.com project link.")
        params = [("seo_urls[]", m.group(1)), ("full_description", "true"), ("job_details", "true"),
                  ("user_details", "true"), ("user_employer_reputation", "true"), ("user_status", "true"),
                  ("user_country_details", "true")]
        res = self._req("GET", "projects/0.1/projects/", params=params)
        projects = res.get("projects") or []
        if not projects:
            raise FreelancerError("Freelancer.com didn't find that project (closed or private?).")
        users = res.get("users") or {}
        p = projects[0]
        return normalize(p, users.get(str(p.get("owner_id"))) or users.get(p.get("owner_id")) or {})

    def bids(self, bid_ids):
        if not bid_ids:
            return []
        params = [("bids[]", int(b)) for b in bid_ids] + [("limit", len(bid_ids))]
        return self._req("GET", "projects/0.1/bids/", params=params).get("bids") or []


def awarded(bid):
    """True if a bid object says the client awarded (or you accepted) the project."""
    status = str(bid.get("award_status") or "").lower()
    front = str(bid.get("frontend_bid_status") or "").lower()
    return status in ("awarded", "accepted") or front in ("in_progress", "complete", "awarded") \
        or bool(bid.get("time_awarded") and status not in ("revoked", "rejected", "canceled", "cancelled"))


def _g(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def normalize(p, owner):
    """A project from the API in the shape the rest of BidPilot uses."""
    cur = p.get("currency") or {}
    code = cur.get("code") or "USD"
    rate = cur.get("exchange_rate") or (1 if code == "USD" else None)   # 1 unit of the currency in USD
    budget = p.get("budget") or {}
    lo, hi = budget.get("minimum"), budget.get("maximum")
    usd = (lambda x: round(float(x) * float(rate), 2) if x not in (None, "") and rate else None)
    kind = p.get("type") if p.get("type") in ("fixed", "hourly") else "unknown"
    rep = _g(owner, "employer_reputation", "entire_history") or {}
    status = owner.get("status") or {}
    reg = owner.get("registration_date")
    seo = p.get("seo_url") or str(p.get("id"))
    client = {k: v for k, v in {
        "name": owner.get("display_name") or owner.get("username"),
        "country": _g(owner, "location", "country", "name"),
        "rating": rep.get("overall"),
        "reviews": rep.get("reviews"),
        "payment_verified": status.get("payment_verified"),
        "projects_posted": rep.get("all"),
        "hire_rate": round(100 * rep["complete"] / rep["all"]) if rep.get("all") and rep.get("complete") is not None else None,
        "member_since": datetime.fromtimestamp(reg, timezone.utc).strftime("%b %Y") if isinstance(reg, (int, float)) else None,
    }.items() if v not in (None, "")}
    posted = p.get("time_submitted")
    return {
        "id": p.get("id"),
        "slug": f"fl:{p.get('id')}",
        "url": f"{SITE}/projects/{seo}",
        "title": p.get("title") or "",
        "description": p.get("description") or p.get("preview_description") or "",
        "type": kind,
        "currency": code,
        "currency_sign": cur.get("sign") or "",
        "exchange_rate": rate,
        "budget_min": lo, "budget_max": hi,
        "budget_min_usd": usd(lo), "budget_max_usd": usd(hi),
        "bid_count": _g(p, "bid_stats", "bid_count"),
        "bid_avg": _g(p, "bid_stats", "bid_avg"),
        "skills": [j.get("name") for j in p.get("jobs") or [] if j.get("name")],
        "posted": datetime.fromtimestamp(posted, timezone.utc).isoformat() if isinstance(posted, (int, float)) else "",
        "client": client,
        "language": p.get("language") or "",
        "upgrades": [k for k, v in (p.get("upgrades") or {}).items() if v is True],
    }


def page_text(p):
    """The project as text, like a project page, for Claude."""
    money = (lambda x: f"{p['currency_sign'] or ''}{x:g} {p['currency']}" if isinstance(x, (int, float)) else "?")
    per = "/h" if p["type"] == "hourly" else ""
    budget = f"{money(p['budget_min'])} - {money(p['budget_max'])}{per}" if p.get("budget_max") else \
        f"from {money(p['budget_min'])}{per}" if p.get("budget_min") else "not shown"
    if p["currency"] != "USD" and p.get("budget_max_usd"):
        budget += f" (about ${p['budget_min_usd'] or 0:g} - ${p['budget_max_usd']:g} USD)"
    c = p.get("client") or {}
    client = ", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in c.items()) or "no details"
    lines = [f"Freelancer.com project: {p['title']}", f"Type: {p['type']} price · Budget: {budget}",
             f"Bids so far: {p.get('bid_count') if p.get('bid_count') is not None else 'unknown'}"
             + (f" (average {money(p['bid_avg'])})" if isinstance(p.get("bid_avg"), (int, float)) else ""),
             f"Skills: {', '.join(p['skills']) or 'not listed'}", f"Posted: {p.get('posted') or 'unknown'}",
             f"Client: {client}"]
    if p.get("upgrades"):
        lines.append("Upgrades: " + ", ".join(p["upgrades"]))
    lines += ["", "Description:", p.get("description") or ""]
    return "\n".join(lines)


def bid_form(p):
    """A form like the bid form on the site, so Claude fills it the same way as on Workana."""
    per = "per hour" if p["type"] == "hourly" else "for the whole project"
    rng = f"{p['budget_min']:g}-{p['budget_max']:g}" if isinstance(p.get("budget_min"), (int, float)) and \
        isinstance(p.get("budget_max"), (int, float)) else "not shown"
    fields = [
        {"idx": 0, "kind": "textarea", "label": "Describe your proposal (what the client reads). Plain text, "
                                                "under 1,500 characters.", "required": True, "name": "description"},
        {"idx": 1, "kind": "text", "input_type": "number", "label": f"Bid amount in {p['currency']} {per} (client's "
                                                                    f"budget {rng} {p['currency']})", "required": True,
         "name": "amount"},
        {"idx": 2, "kind": "text", "input_type": "number", "label": "This project will be delivered in (days)",
         "required": True, "name": "period"},
        {"idx": 3, "kind": "button", "label": "Place bid", "name": "submit"},
    ]
    context = (f"Freelancer.com bid form. Amounts are in {p['currency']}"
               + (f"; 1 {p['currency']} ≈ {p['exchange_rate']:g} USD" if p['currency'] != 'USD' and p.get('exchange_rate') else "")
               + ". Write the amount as a plain number.")
    return {"fields": fields, "context": context, "api": True, "currency": p["currency"], "rate": p.get("exchange_rate")}


def read_bid(values, p):
    """(amount, period, description) from Claude's filled form; raises ValueError when something's missing."""
    v = {int(x["idx"]): str(x["value"]).strip() for x in values}
    desc = v.get(0, "")
    num = (lambda s: float(re.sub(r"[^\d.]", "", s.replace(",", ""))) if re.search(r"\d", s or "") else None)
    amount, period = num(v.get(1, "")), num(v.get(2, ""))
    if not desc or len(desc) < 50:
        raise ValueError("The proposal text is missing or too short.")
    if not amount or amount <= 0:
        raise ValueError("The bid amount is missing.")
    if not period or period < 1:
        raise ValueError("The delivery time is missing.")
    if isinstance(p.get("budget_max"), (int, float)) and p["budget_max"] and amount > p["budget_max"] * 1.5:
        raise ValueError(f"The amount ({amount:g} {p['currency']}) is far above the client's budget.")
    return amount, int(round(period)), desc


def usd(amount, p):
    rate = p.get("exchange_rate")
    return round(float(amount) * float(rate), 2) if amount is not None and rate else None


def since_timestamp(minutes):
    return int(time.time() - 60 * minutes)

