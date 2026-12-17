"""Read a previous client's own website for contact details: phone, email, address, trade.

Polite and free: goes through the shared Fetcher (robots.txt, per-host pacing, daily cap).
Only the homepage, plus the contact page when the homepage lacks a phone or address.
A site that cannot be read is reported with the reason; nothing is guessed.
`extract` is pure, so it is tested on saved HTML.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from leadbeast.contacts import verify as V
from leadbeast.detectors.helpers import COMING_SOON, PARKED_PATTERNS, PageCache, text_of
from leadbeast.identity import normalise as N

US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS",
    "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY",
    "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC", "PR",
}
STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA",
    "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT",
    "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "district of columbia": "DC", "puerto rico": "PR",
}

# schema.org LocalBusiness types -> trade
LD_TRADES = {
    "plumber": "plumbing", "roofingcontractor": "roofing", "hvacbusiness": "hvac",
    "electrician": "electrician", "autorepair": "auto repair", "autobodyshop": "auto body",
    "autodealer": "auto sales", "movingcompany": "moving", "housepainter": "painting",
    "locksmith": "locksmith", "dentist": "dental", "generalcontractor": "construction",
    "homeandconstructionbusiness": "construction", "realestateagent": "real estate",
    "cafeorcoffeeshop": "cafe", "restaurant": "restaurant", "pestcontrol": "pest control",
    "drycleaningorlaundry": "cleaning", "towingservice": "towing", "notary": "notary",
    "photographer": "photography", "landscaper": "landscaping",
}
# keyword -> trade, checked in order against the title, description and main heading
TRADE_WORDS: list[tuple[str, str]] = [
    ("towing", r"\btow(ing)?\b|wrecker|roadside"), ("junk removal", r"\bjunk\b|hauling|dumpster"),
    ("roofing", r"\broof"), ("plumbing", r"plumb|drain"), ("hvac", r"\bhvac\b|heating|air condition|mini split"),
    ("electrician", r"electric"), ("cleaning", r"clean|maid|janitor"), ("moving", r"\bmov(ing|ers)\b"),
    ("landscaping", r"landscap|lawn|tree|irrigation|arbor"), ("painting", r"paint|pressure wash|power wash"),
    ("auto repair", r"auto repair|mechanic|diesel|truck repair|collision|auto body|detail"),
    ("auto sales", r"auto sales|car sales|used cars|auto broker"), ("limousine", r"limo|car service|chauffeur"),
    ("handyman", r"handyman"), ("construction", r"construct|remodel|contractor|builder|drywall|concrete|demolition"),
    ("flooring", r"floor"), ("garage doors", r"garage door"), ("pest control", r"pest"),
    ("locksmith", r"locksmith"), ("real estate", r"real estate|realtor|properties"), ("notary", r"notary"),
    ("home care", r"caregiver|home care|personal care"), ("photography", r"photograph"),
    ("transport", r"transport|delivery|trucking|logistics"),
]
PHONE_TEXT = re.compile(r"(?<!\d)(?:\+?1[\s.\-]?)?\(?([2-9]\d{2})\)?[\s.\-]?(\d{3})[\s.\-]?(\d{4})(?!\d)")
TEL = re.compile(r'href=["\']tel:([^"\']+)["\']', re.I)
MAILTO = re.compile(r'href=["\']mailto:([^"\'?]+)', re.I)
EMAIL_TEXT = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
CONTACT_HREF = re.compile(r'href=["\']([^"\'#]*contact[^"\']*)["\']', re.I)
STREET_CITY = re.compile(
    r"(\d{1,6}\s+[A-Za-z0-9.' \-]{3,50}?(?:\s(?:Suite|Ste|Unit|#)\s?[\w\-]+)?),\s*"
    r"([A-Z][A-Za-z.' \-]{2,30}?),?\s+([A-Z]{2})\.?,?\s+(\d{5})(?:-\d{4})?\b")
CITY_ONLY = re.compile(r"\b([A-Z][A-Za-z.' \-]{2,30}?),\s*([A-Z]{2})\.?\s+(\d{5})(?:-\d{4})?\b")


@dataclass(frozen=True)
class SiteFacts:
    ok: bool
    note: str = ""  # why it could not be read, or a warning (parked, coming soon)
    phone: str | None = None
    email: str | None = None
    address_line: str | None = None
    city: str | None = None
    state: str | None = None
    postcode: str | None = None
    trade: str | None = None
    contact_url: str | None = None

    def merged(self, other: SiteFacts) -> SiteFacts:
        """Fill gaps from another page of the same site."""
        return replace(self, **{k: getattr(other, k) for k in
                                ("phone", "email", "address_line", "city", "state", "postcode", "trade")
                                if not getattr(self, k) and getattr(other, k)})


def _ld_objects(tree: HTMLParser) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def walk(x: Any) -> None:
        if isinstance(x, list):
            for i in x:
                walk(i)
        elif isinstance(x, dict):
            out.append(x)
            for k in ("@graph", "mainEntity", "provider", "publisher", "author"):
                if k in x:
                    walk(x[k])

    for node in tree.css('script[type="application/ld+json"]'):
        try:
            walk(json.loads(node.text() or ""))
        except (ValueError, TypeError):
            continue
    return out


def _types(o: dict[str, Any]) -> list[str]:
    t = o.get("@type") or []
    return [str(x).lower() for x in (t if isinstance(t, list) else [t])]


def _state(raw: str | None) -> str | None:
    s = (raw or "").strip().rstrip(".")
    if s.upper() in US_STATES:
        return s.upper()
    return STATE_NAMES.get(s.lower())


def _first_phone(cands: list[str]) -> str | None:
    for c in cands:
        if p := N.phone(c):
            return p
    return None


def extract(html: str, url: str) -> SiteFacts:
    """Contact details from one page of the business's own site. Pure."""
    tree = HTMLParser(html or "<html></html>")
    low = (html or "").lower()
    note = ""
    if any(re.search(p, low) for p in PARKED_PATTERNS):
        note = "website looks parked or for sale"
    elif any(re.search(p, low) for p in COMING_SOON) and len(low) < 15000:
        note = "website says coming soon"

    phone = email = line1 = city = state = postcode = trade = None
    # 1. structured data (most reliable)
    for o in _ld_objects(tree):
        tel = o.get("telephone")
        if not phone and isinstance(tel, str | list):
            phone = _first_phone(tel if isinstance(tel, list) else [tel])
        em = o.get("email")
        if not email and isinstance(em, str) and V.syntax_ok(em.removeprefix("mailto:").strip().lower()):
            email = em.removeprefix("mailto:").strip().lower()
        addr = o.get("address")
        addr = addr[0] if isinstance(addr, list) and addr else addr
        if not city and isinstance(addr, dict):
            line1 = (addr.get("streetAddress") or None) and str(addr["streetAddress"]).strip()
            city = (addr.get("addressLocality") or None) and str(addr["addressLocality"]).strip()
            state = _state(addr.get("addressRegion"))
            postcode = (str(addr.get("postalCode") or "").strip()[:5]) or None
        if not trade:
            trade = next((LD_TRADES[t] for t in _types(o) if t in LD_TRADES), None)

    # 2. links
    if not phone:
        phone = _first_phone(TEL.findall(html or ""))
    if not email:
        for e in MAILTO.findall(html or ""):
            e = e.strip().lower()
            if V.syntax_ok(e):
                email = e
                break

    # 3. visible text
    text = text_of(HTMLParser(html or "<html></html>"))
    if not phone:
        phone = _first_phone([" ".join(m) for m in PHONE_TEXT.findall(text)][:10])
    if not email:
        own = N.domain(url)
        found = [e.lower() for e in EMAIL_TEXT.findall(text) if V.syntax_ok(e.lower())]
        email = next((e for e in found if N.domain(e) == own), found[0] if found else None)
    if not city:
        m = STREET_CITY.search(text)
        if m and _state(m.group(3)):
            line1, city, state, postcode = m.group(1).strip(), m.group(2).strip(), _state(m.group(3)), m.group(4)
        else:
            for m in CITY_ONLY.finditer(text):
                if _state(m.group(2)):
                    city, state, postcode = m.group(1).strip(), _state(m.group(2)), m.group(3)
                    break

    # 4. trade from what the site says it does
    if not trade:
        title = tree.css_first("title")
        desc = tree.css_first('meta[name="description"]')
        h1 = tree.css_first("h1")
        blurb = " ".join(x for x in (
            title.text() if title else "", (desc.attributes.get("content") or "") if desc else "",
            h1.text() if h1 else "") if x).lower()
        trade = next((t for t, rx in TRADE_WORDS if re.search(rx, blurb)), None)

    m = CONTACT_HREF.search(html or "")
    contact = urljoin(url, m.group(1)) if m else None
    return SiteFacts(ok=True, note=note, phone=phone, email=email, address_line=line1, city=city,
                     state=state, postcode=postcode, trade=trade, contact_url=contact)


REASONS = {"robots": "the site's robots.txt does not allow reading it", "blocked": "the site blocked us",
           "ssl": "the site's security certificate is broken", "dns": "the website address does not exist",
           "timeout": "the site did not answer", "transport": "could not connect to the site",
           "server": "the site kept returning server errors"}


def _why(err: str) -> str:
    return REASONS.get(err) or ("the page was not found" if err == "http_404" else f"site error ({err})")


def variants(url: str) -> list[str]:
    """Other free ways to reach the same site: http instead of broken https, www / no www,
    and the homepage instead of a deep link. Pure."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    hosts = [host, host.removeprefix("www.") if host.startswith("www.") else "www." + host]
    out: list[str] = []
    for scheme in (parts.scheme, "http" if parts.scheme == "https" else "https"):
        for h in hosts:
            for path in ([parts.path] if parts.path not in ("", "/") else []) + ["/"]:
                u = urlunsplit((scheme, h, path, "", ""))
                if u not in out and u.rstrip("/") != url.rstrip("/"):
                    out.append(u)
    return out[:6]


async def _live(cache: PageCache, url: str) -> tuple[Any, str]:
    """First reachable address for the site, else (None, why the original failed)."""
    first = await cache.get(url)
    if first.ok:
        return first, ""
    if first.error == "robots":
        return None, _why("robots")
    for alt in variants(url):
        page = await cache.get(alt)
        if page.ok:
            return page, ""
    return None, _why(first.error or "unreadable")


class ArchiveBusy(Exception):
    """archive.org refused or failed the lookup: unknown, not 'no copy'."""


async def _cdx(cache: PageCache, query: str) -> list[list[str]]:
    cdx = await cache.get("https://web.archive.org/cdx/search/cdx?output=json&filter=statuscode:200"
                          "&filter=mimetype:text/html&fl=timestamp,original&" + query)
    if not cdx.ok:
        raise ArchiveBusy(cdx.error or "error")
    try:
        return [r for r in json.loads(cdx.html or "[]")[1:] if len(r) >= 2 and len(str(r[0])) >= 8]
    except ValueError as e:
        raise ArchiveBusy("bad answer") from e


async def _snapshots(cache: PageCache, host: str, keep: int = 4) -> list[tuple[str, str]]:
    """Archived copies (free, public Internet Archive), newest first: the homepage, or, if it was
    never saved, any saved page of the site with contact / about pages first. [(timestamp, url)]."""
    rows = await _cdx(cache, f"url={host}/&collapse=timestamp:6&limit=-24")
    if rows:
        return [(str(r[0]), str(r[1])) for r in reversed(rows)][:keep]
    rows = await _cdx(cache, f"url={host}/*&collapse=urlkey&limit=-60")
    if not rows and not host.startswith("www."):
        rows = await _cdx(cache, f"url=www.{host}/*&collapse=urlkey&limit=-60")

    def useful(r: list[str]) -> tuple[int, str]:
        u = str(r[1]).lower()
        return (0 if "contact" in u else 1 if "about" in u else 2, "".join(reversed(str(r[0]))))

    return [(str(r[0]), str(r[1])) for r in sorted(rows, key=useful)][:keep]


async def _archived(cache: PageCache, url: str) -> tuple[Any, str, SiteFacts | None]:
    """Newest archived copy that still shows contact details (else the newest one at all).
    Returns (page, 'YYYY-MM-DD', facts) or (None, '', None)."""
    host = urlsplit(url).hostname or ""
    fallback: tuple[Any, str, SiteFacts | None] = (None, "", None)
    for ts, original in await _snapshots(cache, host):
        # id_ = the page exactly as the site served it, without the archive's toolbar
        page = await cache.get(f"https://web.archive.org/web/{ts}id_/{original}")
        if not page.ok:
            continue
        day = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
        facts = extract(page.html, url)
        if facts.phone or facts.city or facts.email:
            return page, day, facts
        if fallback[0] is None:
            fallback = (page, day, facts)
    return fallback


async def read_site(cache: PageCache, url: str | None, archive: bool = True) -> SiteFacts:
    """Homepage (or a working variant of it), then the contact page if phone or address is missing.
    If the live site cannot be read for any reason except robots.txt, fall back to the Internet
    Archive's latest copy, marked as such."""
    if not url:
        return SiteFacts(ok=False, note="no website")
    home, why = await _live(cache, url)
    note, base = "", url
    if home is None:
        if not archive or "robots.txt" in why:
            return SiteFacts(ok=False, note=why)
        try:
            home, day, found = await _archived(cache, url)
        except ArchiveBusy:
            return SiteFacts(ok=False, note=f"{why}; the Internet Archive was busy, try again later")
        if home is None or found is None:
            return SiteFacts(ok=False, note=f"{why}; no archived copy found")
        note, facts = f"from an archived copy of {day} ({why})", found
    else:
        base = home.result.final_url if home.result else url
        facts = extract(home.html, base)
    if facts.contact_url and (not facts.phone or not facts.city) and N.domain(facts.contact_url) == N.domain(url):
        contact = facts.contact_url
        if note:  # same snapshot era for the contact page
            contact = re.sub(r"(/web/\d+id_/).*$", lambda m: m.group(1) + facts.contact_url, home.url)
        page = await cache.get(contact)
        if page.ok:
            facts = facts.merged(extract(page.html, facts.contact_url))
    if note:
        facts = replace(facts, note=(note + ("; " + facts.note if facts.note else ""))[:300])
    return facts
