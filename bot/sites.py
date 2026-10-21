"""The freelance sites BidPilot works with through the browser, and how to recognise their links."""
import re
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Site:
    key: str
    name: str
    host: str              # matches host and its subdomains
    job_path: re.Pattern   # project page path; group(1) is the project's slug
    canonical: str         # project URL from its slug
    login_url: str
    bid_link_hint: str     # part of the link that opens the proposal form, if there is one
    bid_words: tuple       # button/link texts that open the proposal form
    slug_prefix: str = ""  # keeps slugs unique across sites in the history

    def job(self, url):
        """(history slug, canonical URL) if the URL is a project page on this site."""
        try:
            p = urlsplit(url)
        except ValueError:
            return None
        host = (p.hostname or "").lower()
        if p.scheme not in ("http", "https") or not (host == self.host or host.endswith("." + self.host)):
            return None
        m = self.job_path.match(p.path)
        if not m:
            return None
        return self.slug_prefix + m.group(1), self.canonical.format(slug=m.group(1))


WORKANA = Site(
    key="workana", name="Workana", host="workana.com",
    job_path=re.compile(r"^/(?:[a-z]{2}(?:[-_][a-z]{2})?/)?job/([A-Za-z0-9_\-%.]+?)/?$", re.I),
    canonical="https://www.workana.com/job/{slug}",
    login_url="https://www.workana.com/login", bid_link_hint="/messages/bid/",
    bid_words=("place a bid", "send proposal", "send a proposal", "make a proposal", "hacer una propuesta",
               "enviar propuesta", "enviar proposta", "fazer uma proposta", "postularme", "candidatar"),
)

FREELAS99 = Site(
    key="freelas99", name="99Freelas", host="99freelas.com.br",
    job_path=re.compile(r"^/project/([a-z0-9][a-z0-9-]*-\d+)/?$", re.I),
    canonical="https://www.99freelas.com.br/project/{slug}",
    login_url="https://www.99freelas.com.br/login", bid_link_hint="/proposal",
    bid_words=("enviar proposta", "fazer proposta", "enviar orçamento", "send proposal"),
    slug_prefix="99f:",
)

SITES = {s.key: s for s in (WORKANA, FREELAS99)}
NAMES = {"workana": "Workana", "freelas99": "99Freelas", "freelancer": "Freelancer.com"}


def detect(url):
    """{"platform", "slug", "url"} for a project link on any browser site, else None."""
    for site in SITES.values():
        j = site.job(url)
        if j:
            return {"platform": site.key, "slug": j[0], "url": j[1]}
    return None


def path_matches(site, href, base):
    """For links found on a page (relative or absolute): (slug, absolute URL) if it's a project of this site."""
    try:
        p = urlsplit(href)
    except ValueError:
        return None
    m = site.job_path.match(p.path or "")
    if not m:
        return None
    from urllib.parse import urljoin
    return site.slug_prefix + m.group(1), urljoin(base, p.path)

