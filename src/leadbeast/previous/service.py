"""Previous clients: the stored list, matching against the call list, import, and website reading."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from leadbeast.core.clock import now
from leadbeast.db import models as m
from leadbeast.identity import normalise as N
from leadbeast.previous import keys as K
from leadbeast.previous.crawl import SiteFacts, read_site
from leadbeast.previous.sheet import SheetRow, parse, read_rows


class PreviousClientError(ValueError):
    """Input that cannot be saved. The message is shown to the admin."""


@dataclass(frozen=True)
class PrevMatch:
    """What the call list shows for a business that is on the previous-clients list."""

    id: UUID
    name: str
    status: str  # on_hold | inactive
    how: str  # linked | website | phone | name and city

    @property
    def status_label(self) -> str:
        return K.STATUS_LABELS.get(self.status, self.status)


# ---------------------------------------------------------------------------- matching
def _prev_key(p: m.PreviousClient) -> K.PrevKey:
    return K.PrevKey(id=p.id, site=p.site_key, phone=p.phone_e164, name=N.name(p.name),
                     city=K.city_key(p.city), business_id=p.business_id)


async def _business_keys(s: AsyncSession, only: UUID | None = None) -> list[K.BizKey]:
    rows = (await s.execute(text(
        "select b.id, b.website_url, b.domain, b.phone_e164, b.canonical_name, b.address->>'city' "
        "from business b where b.status <> 'removed' and (cast(:b as uuid) is null or b.id = :b)"),
        {"b": only})).all()
    if not rows:
        return []
    phones: dict[UUID, set[str]] = {r[0]: ({r[3]} if r[3] else set()) for r in rows}
    for bid, ph in (await s.execute(text(
            "select business_id, phone_e164 from contact where phone_e164 is not null and eligible "
            "and business_id = any(:ids)"), {"ids": list(phones)})).all():
        phones[bid].add(ph)
    out = []
    for bid, url, dom, _, name, city in rows:
        site = K.site_key(url) or (dom if dom and dom not in K.SHARED_HOSTS else None)
        out.append(K.BizKey(bid, site, frozenset(phones[bid]), N.name(name), K.city_key(city)))
    return out


async def match_map(s: AsyncSession, only: UUID | None = None) -> dict[UUID, PrevMatch]:
    """business id -> previous client, for every business on the call list (or just one)."""
    prevs = (await s.scalars(select(m.PreviousClient))).all()
    if not prevs:
        return {}
    by_id = {p.id: p for p in prevs}
    found = K.match([_prev_key(p) for p in prevs], await _business_keys(s, only))
    return {bid: PrevMatch(x.previous_id, by_id[x.previous_id].name, by_id[x.previous_id].status, x.how)
            for bid, x in found.items()}


# ---------------------------------------------------------------------------- page
@dataclass
class ListRow:
    p: m.PreviousClient
    business_id: UUID | None = None
    business_name: str = ""
    how: str = ""

    @property
    def status_label(self) -> str:
        return K.STATUS_LABELS.get(self.p.status, self.p.status)

    @property
    def off_call_list(self) -> bool:
        """Work stopped as In-Active: the business is kept off the call list."""
        return bool(self.business_id) and self.how == "linked" and self.p.status == "inactive"

    @property
    def location(self) -> str:
        region = " ".join(y for y in (self.p.state, self.p.postcode) if y)
        return ", ".join(x for x in (self.p.city, region) if x)


SHOW = {"matched": "found on our call list", "unreadable": "website not readable",
        "archived": "details from an archived copy (site down)"}


async def listing(s: AsyncSession, q: str = "", status: str = "",
                  show: str = "") -> tuple[list[ListRow], dict[str, int]]:
    prevs = (await s.scalars(select(m.PreviousClient).order_by(m.PreviousClient.name))).all()
    matches = await match_map(s)
    names = dict((await s.execute(text(
        "select id, canonical_name from business where id = any(:ids)"),
        {"ids": list(matches)})).all()) if matches else {}
    back: dict[UUID, tuple[UUID, str]] = {}
    for bid, mt in matches.items():
        back.setdefault(mt.id, (bid, mt.how))
    rows = [ListRow(p, *(back[p.id][0], names.get(back[p.id][0], ""), back[p.id][1]) if p.id in back else ())
            for p in prevs]
    counts = Counter(r.p.status for r in rows)
    counts.update(total=len(rows), matched=sum(1 for r in rows if r.business_id),
                  unreadable=sum(1 for r in rows if r.p.crawl_status == "not_readable"),
                  archived=sum(1 for r in rows if r.p.crawl_status == "archived"))
    needle = q.strip().lower()
    if needle:
        rows = [r for r in rows if needle in " ".join(x or "" for x in (
            r.p.name, r.p.website, r.p.city, r.p.state, r.p.trade, r.p.phone_e164, r.business_name)).lower()]
    if status:
        rows = [r for r in rows if r.p.status == status]
    if show == "matched":
        rows = [r for r in rows if r.business_id]
    elif show == "unreadable":
        rows = [r for r in rows if r.p.crawl_status == "not_readable"]
    elif show == "archived":
        rows = [r for r in rows if r.p.crawl_status == "archived"]
    return rows, dict(counts)


# ---------------------------------------------------------------------------- edits
def _status(raw: str) -> str:
    st = K.parse_status(raw) or (raw if raw in K.STATUS_LABELS else None)
    if not st:
        raise PreviousClientError("Choose On-Hold or In-Active.")
    return st


async def _find_same(s: AsyncSession, key: str | None, name: str) -> m.PreviousClient | None:
    if key:
        hit = await s.scalar(select(m.PreviousClient).where(m.PreviousClient.site_key == key).limit(1))
        if hit:
            return hit
    for p in (await s.scalars(select(m.PreviousClient).where(
            or_(m.PreviousClient.site_key.is_(None), m.PreviousClient.website.is_(None))))).all():
        if N.name(p.name) == N.name(name):
            return p
    return None


def _apply(p: m.PreviousClient, f: SiteFacts, overwrite: bool = False) -> None:
    p.crawled_at = now()
    archived = f.ok and f.note.startswith("from an archived copy")
    p.crawl_status = "archived" if archived else ("ok" if f.ok else "not_readable")
    p.crawl_note = (f.note or None) and f.note[:300]
    if not f.ok:
        return
    for attr, val in (("phone_e164", f.phone), ("email", f.email), ("address_line", f.address_line),
                      ("city", f.city), ("state", f.state), ("postcode", f.postcode), ("trade", f.trade)):
        if val and (overwrite or not getattr(p, attr)):
            setattr(p, attr, val[:300])


async def read_websites(s: AsyncSession, entries: list[m.PreviousClient], fetcher: Any = None,
                        concurrency: int = 4, overwrite: bool = False) -> Counter[str]:
    """Read each entry's website and fill in what it says. Polite: shared Fetcher, few at a time."""
    from leadbeast.core.http import Fetcher
    from leadbeast.detectors.helpers import PageCache

    own = fetcher is None
    fetcher = fetcher or Fetcher()
    cache, sem, tally = PageCache(fetcher), asyncio.Semaphore(concurrency), Counter[str]()

    async def one(p: m.PreviousClient) -> tuple[m.PreviousClient, SiteFacts]:
        async with sem:
            try:
                return p, await read_site(cache, p.website)
            except Exception as e:  # one bad site never stops the batch
                why = ("the site kept returning server errors" if e.__class__.__name__ == "_Transient"
                       else f"the site could not be read ({e.__class__.__name__}); try again later")
                return p, SiteFacts(ok=False, note=why)

    try:
        for p, f in await asyncio.gather(*(one(p) for p in entries)):
            _apply(p, f, overwrite)
            tally[p.crawl_status] += 1
    finally:
        if own:
            await fetcher.aclose()
    await s.flush()
    return tally


async def add(s: AsyncSession, actor: str, *, name: str, website: str = "", status: str,
              note: str = "", fetcher: Any = None, read: bool = True) -> m.PreviousClient:
    name = K.clean_name(name)
    if not name:
        raise PreviousClientError("Enter the client's name.")
    st = _status(status)
    url = K.clean_url(website) if website.strip() else None
    if website.strip() and not url:
        raise PreviousClientError("That website address does not look right, e.g. https://example.com")
    key = K.site_key(url)
    if same := await _find_same(s, key, name):
        raise PreviousClientError(f"Already on the list as '{same.name}'.")
    p = m.PreviousClient(name=name[:300], website=url, site_key=key, status=st, source="manual",
                         note=note.strip()[:2000] or None, added_by=actor,
                         crawl_status="pending" if url else "not_readable",
                         crawl_note=None if url else "no website")
    s.add(p)
    await s.flush()
    if url and read:
        await read_websites(s, [p], fetcher)
    return p


async def get(s: AsyncSession, pid: UUID) -> m.PreviousClient:
    p = await s.get(m.PreviousClient, pid)
    if p is None:
        raise PreviousClientError("That entry is no longer on the list.")
    return p


async def set_status(s: AsyncSession, pid: UUID, status: str) -> m.PreviousClient:
    p = await get(s, pid)
    p.status = _status(status)
    return p


async def set_note(s: AsyncSession, pid: UUID, note: str) -> m.PreviousClient:
    p = await get(s, pid)
    p.note = note.strip()[:2000] or None
    return p


async def back_to_call_list(s: AsyncSession, pid: UUID) -> m.PreviousClient:
    """Unlink the business, so an In-Active one shows on the call list again (with the tag if it
    still matches by website or phone). The entry stays on the Previous clients list."""
    p = await get(s, pid)
    if not p.business_id:
        raise PreviousClientError("This entry is not linked to a business on the call list.")
    p.business_id = None
    note = f"Put back on the call list {now():%d %b %Y}."
    p.note = f"{p.note}\n{note}" if p.note else note
    return p


async def remove(s: AsyncSession, pid: UUID) -> str:
    p = await get(s, pid)
    name = p.name
    await s.delete(p)
    return name


async def reread(s: AsyncSession, pid: UUID, fetcher: Any = None) -> m.PreviousClient:
    p = await get(s, pid)
    if not p.website:
        raise PreviousClientError("This entry has no website to read.")
    await read_websites(s, [p], fetcher, overwrite=True)
    return p


async def from_business(s: AsyncSession, bid: UUID, status: str, actor: str,
                        note: str | None = None, source: str = "client_ended") -> m.PreviousClient:
    """Put a call-list business on the previous-clients list (Client ended moves an existing entry;
    picking it by hand refuses one that is already there)."""
    st = _status(status)
    b = await s.get(m.Business, bid)
    if b is None or b.status == "removed":
        raise PreviousClientError("That business is not on the call list.")
    p = await s.scalar(select(m.PreviousClient).where(m.PreviousClient.business_id == bid).limit(1))
    if p is None and (hit := (await match_map(s, only=bid)).get(bid)):
        p = await s.get(m.PreviousClient, hit.id)
    if p is not None and source == "manual":
        raise PreviousClientError(f"{b.canonical_name} is already on the list as '{p.name}'.")
    addr = b.address or {}
    if p is None:
        p = m.PreviousClient(
            name=b.canonical_name, website=b.website_url, site_key=K.site_key(b.website_url),
            phone_e164=b.phone_e164, address_line=addr.get("line1"), city=addr.get("city"),
            state=addr.get("state"), postcode=addr.get("postcode") or b.postcode, trade=b.trade,
            crawl_status="ok", crawl_note="details copied from the call list", crawled_at=now(),
            source=source, added_by=actor)
        s.add(p)
    p.status, p.business_id = st, bid
    if note:
        p.note = (f"{p.note}\n" if p.note else "") + note.strip()[:1000]
    await s.flush()
    return p


# ---------------------------------------------------------------------------- import
async def import_rows(s: AsyncSession, rows: list[SheetRow], actor: str) -> tuple[list[m.PreviousClient],
                                                                                    Counter[str]]:
    """Add new clients, update the status of ones already on the list. Returns rows to read."""
    tally: Counter[str] = Counter()
    to_read: list[m.PreviousClient] = []
    for r in rows:
        key = K.site_key(r.website)
        same = await _find_same(s, key, r.name)
        if same:
            if same.status != r.status:
                same.status = r.status or same.status
                tally["status changed"] += 1
            else:
                tally["already on the list"] += 1
            continue
        p = m.PreviousClient(name=r.name[:300], website=r.website, site_key=key, status=r.status,
                             source="import", added_by=actor,
                             crawl_status="pending" if r.website else "not_readable",
                             crawl_note=None if r.website else "no website")
        s.add(p)
        to_read.append(p)
        tally["added"] += 1
    await s.flush()
    return to_read, tally


async def call_list_choices(s: AsyncSession) -> list[tuple[UUID, str]]:
    """Call-list businesses not yet on the previous-clients list, for the "pick" dropdown."""
    on_list = set(await match_map(s))
    rows = (await s.execute(text(
        "select id, canonical_name, coalesce(address->>'city', '') from business "
        "where status <> 'removed' order by lower(canonical_name)"))).all()
    return [(bid, f"{name} · {city}" if city else name) for bid, name, city in rows if bid not in on_list]


def read_file(path: Path) -> tuple[list[SheetRow], list[str]]:
    return parse(read_rows(path))


async def retry_unreadable(s: AsyncSession) -> int:
    """Queue every unreadable website for another try, except sites whose robots.txt says no."""
    rows = (await s.scalars(select(m.PreviousClient).where(
        m.PreviousClient.crawl_status == "not_readable", m.PreviousClient.website.is_not(None)))).all()
    n = 0
    for p in rows:
        if "robots.txt" not in (p.crawl_note or ""):
            p.crawl_status, n = "pending", n + 1
    await s.flush()
    return n


async def pending(s: AsyncSession, limit: int = 1000) -> list[m.PreviousClient]:
    return list((await s.scalars(select(m.PreviousClient).where(
        m.PreviousClient.crawl_status == "pending", m.PreviousClient.website.is_not(None))
        .order_by(m.PreviousClient.created_at).limit(limit))).all())
