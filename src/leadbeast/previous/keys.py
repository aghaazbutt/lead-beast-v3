"""Pure rules for recognising a previous client: website keys, clean names, and the matcher.

A business on the call list is the same as a previous client when (in this order):
  1. it was linked directly (Client ended on the call desk),
  2. their websites have the same key,
  3. they share a phone number,
  4. they have the same normalised name in the same city.
Website keys are the registrable domain (www/sub-pages ignored), except on shared hosting
platforms, where many unrelated businesses share one domain: there the full host (and for
path-based platforms the page path) is the key. On franchise domains the website alone is not
enough; the phone or the exact name must match too.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import UUID

from leadbeast.identity import normalise as N

# One domain, many unrelated sites: match on the full host (subdomain) instead.
SHARED_HOSTS = {
    "systematicitsolutions.com", "hostingersite.com", "square.site", "localsplash.com", "wixsite.com",
    "godaddysites.com", "business.site", "weebly.com", "wordpress.com", "squarespace.com", "webflow.io",
    "netlify.app", "vercel.app", "carrd.co", "github.io", "myshopify.com", "site123.me", "jimdosite.com",
    "yolasite.com", "encantobookings.com", "mystrikingly.com", "wix.com", "ueniweb.com",
}
# Sites are pages under one host: the path is part of the key.
PATH_PLATFORMS = {"localsplash.com", "encantobookings.com", "wixsite.com", "wix.com", "ueniweb.com"}
# Franchise / chain domains: many locations share the site, so the website alone proves nothing.
FRANCHISE_DOMAINS = {"homewatchcaregivers.com"}

STATUS_WORDS = {"on-hold": "on_hold", "on hold": "on_hold", "onhold": "on_hold", "hold": "on_hold",
                "on_hold": "on_hold", "paused": "on_hold",
                "in-active": "inactive", "inactive": "inactive", "in active": "inactive",
                "in_active": "inactive", "not active": "inactive"}
STATUS_LABELS = {"on_hold": "On-Hold", "inactive": "In-Active"}


def parse_status(raw: str | None) -> str | None:
    return STATUS_WORDS.get((raw or "").strip().lower())


def clean_name(raw: str | None) -> str:
    """'Homer the Handyman | Las Vegas Handyman <https://docs...>' -> 'Homer the Handyman'."""
    s = re.sub(r"<[^>]*>", " ", raw or "")  # pasted hyperlinks
    s = s.replace("�", "'").replace("’", "'")
    s = s.split(" | ")[0]
    return re.sub(r"\s+", " ", s).strip(" -|")


def clean_url(raw: str | None) -> str | None:
    """First URL in a cell, with a scheme. None if it is not a website."""
    s = (raw or "").strip()
    first = s.split("<")[0].strip()
    if not first:  # only a pasted hyperlink
        m = re.search(r"<([^>]+)>", s)
        first = m.group(1).strip() if m else ""
    first = first.split()[0] if first else ""
    return N.website_url(first) if first else None


def site_key(url: str | None) -> str | None:
    u = N.website_url(url) if url else None
    if not u:
        return None
    parts = urlsplit(u)
    host = (parts.hostname or "").lower().removeprefix("www.")
    dom = N.domain(host)
    if not dom:
        return None
    if dom not in SHARED_HOSTS:
        return dom
    if dom in PATH_PLATFORMS:
        path = "/".join(p for p in parts.path.lower().split("/") if p)
        return f"{host}/{path}" if path else host
    return host


def is_franchise(key: str | None) -> bool:
    return bool(key) and key in FRANCHISE_DOMAINS


def city_key(raw: str | None) -> str:
    return N.name(raw or "")


# ---------------------------------------------------------------------------- matcher
@dataclass(frozen=True)
class PrevKey:
    id: UUID
    site: str | None
    phone: str | None
    name: str  # normalised
    city: str  # normalised
    business_id: UUID | None = None


@dataclass(frozen=True)
class BizKey:
    id: UUID
    site: str | None
    phones: frozenset[str] = field(default_factory=frozenset)
    name: str = ""
    city: str = ""


@dataclass(frozen=True)
class Match:
    previous_id: UUID
    how: str  # linked | website | phone | name and city


def match(prevs: Iterable[PrevKey], bizs: Iterable[BizKey]) -> dict[UUID, Match]:
    """business id -> the previous client it is. Pure."""
    prevs = list(prevs)
    linked = {p.business_id: p for p in prevs if p.business_id}
    by_site: dict[str, PrevKey] = {}
    by_phone: dict[str, PrevKey] = {}
    by_name_city: dict[tuple[str, str], PrevKey] = {}
    for p in prevs:
        if p.site:
            by_site.setdefault(p.site, p)
        if p.phone:
            by_phone.setdefault(p.phone, p)
        if p.name and p.city:
            by_name_city.setdefault((p.name, p.city), p)
    out: dict[UUID, Match] = {}
    for b in bizs:
        if b.id in linked:
            out[b.id] = Match(linked[b.id].id, "linked")
            continue
        p = by_site.get(b.site) if b.site else None
        proven = not is_franchise(b.site) or (p and ((p.phone and p.phone in b.phones) or
                                                     (p.name and p.name == b.name)))
        if p and proven:
            out[b.id] = Match(p.id, "website")
            continue
        p = next((by_phone[ph] for ph in sorted(b.phones) if ph in by_phone), None)
        if p:
            out[b.id] = Match(p.id, "phone")
            continue
        p = by_name_city.get((b.name, b.city)) if b.name and b.city else None
        if p:
            out[b.id] = Match(p.id, "name and city")
    return out
