"""Call desk tracking: has a business been called, what happened, and is it a customer.

Every result the caller logs is one append-only `call_activity` row; a business's current call
status is worked out from its rows by `derive` (pure). Rules:

Prospects
  * no rows                      -> Not contacted
  * Call pressed, nothing logged since -> flagged "result not logged" until the caller logs it
  * first "Not interested"       -> one more try on a date (default +30 days)
  * second "Not interested"      -> closed (lost)
  * "Do not call"                -> needs fixing: find the right number, re-check, or confirm
Customers
  * "Client" (signed, with what they bought) -> Clients tab, check-in call every 90 days,
    check-in script that offers the next service
  * "Stop work" (admin, any business, with the reason and On-Hold / In-Active) -> previous client,
    added to the Previous clients list:
      On-Hold   -> stays on the call list (On hold tab); "ready to restart?" call after 30 days
      In-Active -> taken OFF the call list (history kept); "Back to call list" on the
                   Previous clients page returns it
    "Business closed" never gets a reminder. The list entry's status wins if an admin edits it.
  * A business found on the Previous clients list (website / phone / name + city) gets a tag only.
Meeting / client / final no are also written to `outcome`, so Market and learning stays right.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from leadbeast.calls.brief import (
    DEFAULT_WORDS,
    LEVEL_ORDER,
    SERVICES,
    TRADE_WORDS,
    Brief,
    call_brief,
    call_list,
)
from leadbeast.core.clock import now
from leadbeast.core.config import get_settings
from leadbeast.db import models as m
from leadbeast.identity.normalise import phone as normalise_phone

# ---------------------------------------------------------------------------- vocabulary
STATUS_LABELS = {
    "not_contacted": "Not contacted",
    "no_answer": "No answer / voicemail",
    "follow_up": "Follow-up",
    "meeting": "Meeting scheduled",
    "client": "Client",
    "not_interested": "Not interested",
    "do_not_call": "Do not call",
    "check_in": "Check-in done",
    "former_client": "Previous client",
}
# What the caller can log, per kind of business.
LOGGABLE = ("no_answer", "follow_up", "meeting", "client", "not_interested", "do_not_call")
CLIENT_LOGGABLE = ("check_in", "no_answer", "follow_up", "meeting", "client", "do_not_call")
FORMER_LOGGABLE = LOGGABLE
CLIENT_KIND_LABEL = {"": "Client (signed up)", "client": "Bought another service",
                     "former": "Signed up again"}

SERVICE_NAMES = {k: v[0] for k, v in SERVICES.items()}

NI_REASONS = {
    "no_budget": "No budget right now",
    "has_provider": "Already has someone",
    "not_needed": "Doesn't see the need",
    "bad_timing": "Bad timing / too busy",
    "other": "Other",
}
DNC_REASONS = {
    "wrong_number": "Wrong number",
    "disconnected": "Number disconnected",
    "wrong_business": "Reached a different business",
    "asked_not_to_call": "Asked not to be called",
    "other": "Other",
}
FIX_CHOICES = {
    "new_number": "Found the correct number",
    "call_again": "Checked: the number is fine, call again",
    "confirmed": "Confirmed: do not call this business",
}
END_REASONS = {
    "price": "Price",
    "not_needed": "Didn't need it any more",
    "competitor": "Went to a competitor",
    "closed": "Business closed",
    "other": "Other",
}
END_STATUS = {"on_hold": "On-Hold", "inactive": "In-Active"}
DUE_WORDS = {"follow_up": "Call back", "meeting": "Meeting", "retry": "One more try",
             "check_in": "Check-in", "restart": "Restart call"}

# Filter tabs on the call list, in order.
GROUPS = {
    "todo": "To call",
    "follow": "Follow-ups",
    "meeting": "Meetings",
    "fix": "Needs fix",
    "client": "Clients",
    "onhold": "On hold",
    "previous": "Previous",
    "closed": "Closed",
}


class CallInputError(ValueError):
    """A call result that cannot be saved as entered. The message is shown to the caller."""


def tz() -> ZoneInfo:
    return ZoneInfo(get_settings().call_desk_tz)


def today() -> date:
    return now().astimezone(tz()).date()


def local(dt: datetime | None) -> datetime | None:
    return dt.astimezone(tz()) if dt else None


def service_names(keys: list[str] | tuple[str, ...]) -> str:
    names = [SERVICE_NAMES.get(k, k) for k in keys]
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else "".join(names)


# ---------------------------------------------------------------------------- pure state
@dataclass(frozen=True)
class Entry:
    kind: str
    actor: str
    at: datetime
    reason: str | None = None
    note: str | None = None
    due_date: date | None = None
    due_time: time | None = None
    phone: str | None = None
    value: Decimal | None = None
    services: tuple[str, ...] = ()
    ended_as: str | None = None

    @property
    def label(self) -> str:
        if self.kind == "dialed":
            return "Pressed Call"
        if self.kind == "fixed":
            return "Issue fixed: " + FIX_CHOICES.get(self.reason or "", "checked").lower()
        if self.kind == "client_ended":
            return "Stopped work"
        if self.kind == "client":
            return "Client: " + service_names(self.services) if self.services else "Client"
        return STATUS_LABELS.get(self.kind, self.kind)

    @property
    def reason_label(self) -> str:
        if self.kind == "do_not_call":
            return DNC_REASONS.get(self.reason or "", self.reason or "")
        if self.kind == "not_interested":
            return NI_REASONS.get(self.reason or "", self.reason or "")
        if self.kind == "client_ended":
            return END_REASONS.get(self.reason or "", self.reason or "")
        return ""


@dataclass
class CallState:
    status: str = "not_contacted"
    group: str = "todo"
    due_date: date | None = None
    due_time: time | None = None
    due_kind: str = ""  # key of DUE_WORDS: what the date is for
    due_today: bool = False
    overdue: bool = False
    attempts: int = 0  # results logged (not counting bare Call presses)
    last_at: datetime | None = None
    last_by: str = ""
    reason: str = ""  # reason key of the latest result
    final: bool = False  # no more tries
    fixed: str = ""  # set when a do-not-call issue was resolved: new_number | call_again
    unlogged: bool = False  # Call pressed, result not logged yet
    dialed_by: str = ""
    dialed_at: datetime | None = None
    ni_count: int = 0  # "not interested" since the last change of customer status
    customer: str = ""  # "" (prospect) | client | former
    client_since: date | None = None
    services: list[str] = field(default_factory=list)  # what they bought (this client period)
    ended_on: date | None = None
    end_reason: str = ""
    end_status: str = ""  # on_hold | inactive (old rows without it count as inactive)
    previous: Any = None  # previous.service.PrevMatch when the business is on the list
    history: list[Entry] = field(default_factory=list)  # newest first

    @property
    def end_status_label(self) -> str:
        return END_STATUS.get(self.end_status, "In-Active")

    @property
    def label(self) -> str:
        if self.status == "do_not_call":
            return "Do not call (confirmed)" if self.group == "closed" else "Do not call"
        if self.fixed and not self.customer:
            return "Fixed, ready to call"
        if self.customer == "client":
            return "Client"
        if self.customer == "former":
            return "On hold" if self.group == "onhold" else "Previous client"
        if self.status == "not_interested":
            return "Not interested, closed" if self.final else "Not interested, one more try"
        return STATUS_LABELS[self.status]

    @property
    def css(self) -> str:
        if self.status == "do_not_call":
            key = "do_not_call"
        elif self.customer:
            key = "client" if self.customer == "client" else (
                "onhold" if self.group == "onhold" else "former")
        else:
            key = "fixed" if self.fixed else self.status
        return f"cs-{key}" + (" cs-closed" if self.group == "closed" else "")

    @property
    def reason_label(self) -> str:
        if self.status == "do_not_call":
            return DNC_REASONS.get(self.reason, "")
        if self.status == "not_interested":
            return NI_REASONS.get(self.reason, "")
        return ""

    @property
    def end_reason_label(self) -> str:
        return END_REASONS.get(self.end_reason, "")

    @property
    def due(self) -> bool:
        return self.due_today or self.overdue

    @property
    def next_is_final(self) -> bool:
        """Logging "not interested" now would close the lead."""
        return self.ni_count >= 1

    @property
    def choices(self) -> list[tuple[str, str]]:
        """Results the caller can log for this business, with their button labels."""
        kinds = CLIENT_LOGGABLE if self.customer == "client" else LOGGABLE
        return [(k, CLIENT_KIND_LABEL[self.customer] if k == "client" else STATUS_LABELS[k])
                for k in kinds]

    @property
    def rank(self) -> int:
        """Work order: what the caller should do first."""
        if self.unlogged:
            return 0
        if self.due:  # any date that has come: follow-up, meeting, check-in, restart
            return 1
        if self.group == "fix":
            return 2
        if self.group == "todo":
            return 3 if self.status == "not_contacted" else 4
        return {"follow": 5, "meeting": 6, "onhold": 7, "client": 8, "previous": 9}.get(self.group, 10)


def _day(dt: datetime) -> date:
    loc = local(dt)
    return loc.date() if loc else dt.date()


def derive(entries: list[Entry], on: date, list_status: str | None = None) -> CallState:
    """Current call status from a business's call log (oldest first). Pure."""
    s = get_settings()
    st = CallState(history=list(reversed(entries)))
    if entries and entries[-1].kind == "dialed":
        st.unlogged, st.dialed_by, st.dialed_at = True, entries[-1].actor, entries[-1].at
    results = [e for e in entries if e.kind != "dialed"]
    st.attempts = sum(1 for e in results if e.kind in LOGGABLE or e.kind == "check_in")
    if not results:
        return st

    # customer lifecycle; results after the last change decide what happens next
    since = -1
    for i, e in enumerate(results):
        if e.kind == "client":
            if st.customer != "client":
                st.customer, st.client_since, st.services = "client", _day(e.at), []
            st.services += [k for k in e.services if k not in st.services]
            since = i
        elif e.kind == "client_ended":  # Stop work: any business, client or not
            st.customer, st.ended_on, st.end_reason = "former", e.due_date or _day(e.at), e.reason or ""
            st.end_status = e.ended_as or "inactive"
            since = i
    if st.customer == "former" and list_status:  # edited on the Previous clients page
        st.end_status = list_status
    tail = results[since + 1:]
    st.ni_count = sum(1 for e in tail if e.kind == "not_interested")

    last = results[-1]
    st.last_at, st.last_by = last.at, last.actor
    st.status, st.reason = last.kind, last.reason or ""

    if last.kind == "fixed":
        dnc = next((e for e in reversed(results) if e.kind == "do_not_call"), None)
        st.reason = (dnc.reason or "") if dnc else ""
        if last.reason == "confirmed":
            st.status, st.group, st.final = "do_not_call", "closed", True
            return st
        st.fixed, st.status = last.reason or "call_again", "not_contacted"
    elif last.kind == "do_not_call":
        st.group = "fix"
        return st

    def due_on(d: date | None, kind: str, t: time | None = None) -> None:
        st.due_date, st.due_time, st.due_kind = d, t, kind if d else ""

    if st.customer == "client":
        st.status, st.group = "client", "client"
        if last.kind in ("follow_up", "meeting"):
            due_on(last.due_date, last.kind, last.due_time)
        else:  # next check-in counts from the last check-in (or the sign-up)
            base = next(e for e in reversed(results) if e.kind in ("client", "check_in"))
            due_on(_day(base.at) + timedelta(days=s.call_checkin_days), "check_in")
    elif st.customer == "former":
        on_hold = st.end_status == "on_hold" and st.end_reason != "closed"
        st.status, st.group = "former_client", "onhold" if on_hold else "previous"
        if last.kind in ("follow_up", "meeting"):  # a date the caller set always counts
            due_on(last.due_date, last.kind, last.due_time)
        elif not on_hold:
            pass  # In-Active (or closed down): no reminder
        elif last.kind == "not_interested":  # On-Hold said no: one more try, then Previous
            st.final = st.ni_count >= 2 or last.due_date is None
            if st.final:
                st.group = "previous"
            else:
                due_on(last.due_date, "retry")
        else:  # just paused, no answer, or number fixed: the restart call is (still) due
            due_on((st.ended_on or on) + timedelta(days=s.call_onhold_days), "restart")
    elif st.fixed or last.kind == "no_answer":
        st.group = "todo"
    elif last.kind in ("follow_up", "meeting"):
        st.group = "follow" if last.kind == "follow_up" else "meeting"
        due_on(last.due_date, last.kind, last.due_time)
    elif last.kind == "not_interested":
        st.final = st.ni_count >= 2 or last.due_date is None
        st.group = "closed" if st.final else "follow"
        if not st.final:
            due_on(last.due_date, "retry")

    if st.due_date:
        st.due_today, st.overdue = st.due_date == on, st.due_date < on
    return st


# ---------------------------------------------------------------------------- scripts
def upsell(b: Brief, st: CallState) -> list[dict[str, str]]:
    """Services a client does not have yet, the ones that fix what we noticed first."""
    have = set(st.services)
    first = [x for x in b.services if x["key"] not in have]
    seen = {x["key"] for x in first}
    service = TRADE_WORDS.get(b.trade, DEFAULT_WORDS)[0]
    rest = [{"key": k, "name": v[0], "pitch": v[1].format(service=service, city=b.city or "your area")}
            for k, v in SERVICES.items() if k not in have and k not in seen]
    return first + rest


WINBACK_LINES = {
    "price": "I know cost was the reason you stopped. We can look at a smaller plan that covers just "
             "the part that matters most to you.",
    "not_needed": "You mentioned you did not need it any more. Has anything changed since then, like "
                  "a slow month or a new service you are offering?",
    "competitor": "How is it going with your new provider? If anything is not working the way you "
                  "hoped, we would be glad to help.",
    "other": "I would love to hear how things are going, and whether there is anything we could have "
             "done better.",
}


def customer_script(b: Brief, st: CallState, agency: str = "") -> dict[str, Any]:
    """Check-in script for a client, restart script for On-Hold, catch-up script for In-Active."""
    customers = TRADE_WORDS.get(b.trade, DEFAULT_WORDS)[1]
    hello = f"Hi {b.owner_first}," if b.owner_first else "Hi, could I speak with the owner?"
    who = f"This is [your name] from {agency or '[agency name]'}."
    bought = service_names(st.services).lower() or "work together"
    gaps = [f.say for f in b.findings if f.service not in st.services]
    if st.customer == "client":
        nxt = upsell(b, st)
        return {
            "opener": f"{hello} {who} I am just checking in on your {bought}. How has it been going?",
            "points": gaps[:2],
            "questions": ["Is everything working the way you want it to?",
                          f"Have you noticed more calls or {customers} since we started?",
                          "Is there anything taking up too much of your time right now?"],
            "close": (f"Would it help if I showed you how {nxt[0]['name'].lower()} could work for you? "
                      "It only takes 15 minutes.") if nxt else
                     "Do you know another business owner who could use the same help? We would look "
                     "after them just as well.",
        }
    when = f" until {st.ended_on:%B %Y}" if st.ended_on else ""
    if st.group == "onhold":  # paused, not gone: ask about restarting
        paused = f" in {st.ended_on:%B}" if st.ended_on else ""
        return {
            "opener": f"{hello} {who} We put your {bought} on hold{paused}. I wanted to check whether "
                      "now is a good time to pick it back up.",
            "points": [WINBACK_LINES[st.end_reason]] if st.end_reason in ("price", "not_needed") else [],
            "questions": ["How has business been since we paused?",
                          f"Are you getting as many {customers} as you would like right now?",
                          "Is anything holding you back from restarting?"],
            "close": "Shall we pick a restart date? I can have everything running again within a week.",
        }
    return {
        "opener": f"{hello} {who} We worked together on your {bought}{when}. I wanted to see how "
                  "things are going.",
        "points": [WINBACK_LINES.get(st.end_reason, WINBACK_LINES["other"]), *gaps[:2]],
        "questions": [f"How have new {customers} been finding you lately?",
                      "What would make it worth working together again?"],
        "close": "Could we book 15 minutes to go over what has changed and what we could do for you now?",
    }


# ---------------------------------------------------------------------------- input checks
def _parse_date(raw: str | None, what: str) -> date | None:
    if not raw or not raw.strip():
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as e:
        raise CallInputError(f"{what} is not a valid date.") from e


def _parse_time(raw: str | None) -> time | None:
    if not raw or not raw.strip():
        return None
    try:
        return time.fromisoformat(raw.strip())
    except ValueError as e:
        raise CallInputError("Meeting time is not a valid time.") from e


def _parse_value(raw: str | None) -> Decimal | None:
    if not raw or not raw.strip():
        return None
    try:
        v = Decimal(raw.strip().replace(",", "").lstrip("$"))
    except InvalidOperation as e:
        raise CallInputError("Deal value must be a number.") from e
    if v < 0 or v >= Decimal("100000000"):
        raise CallInputError("Deal value must be between 0 and 99,999,999.")
    return v


def check_result(kind: str, *, reason: str | None, note: str | None, due_date: str | None,
                 due_time: str | None, value: str | None, current: CallState,
                 on: date, services: list[str] | None = None) -> dict[str, Any]:
    """Validate a call result form. Returns the clean fields for the log row. Pure."""
    if kind not in dict(current.choices):
        raise CallInputError("Pick what happened on the call.")
    note = (note or "").strip()
    if len(note) > 2000:
        raise CallInputError("Note is too long (2,000 characters max).")
    reason = (reason or "").strip() or None
    d = _parse_date(due_date, "The date")
    t = _parse_time(due_time) if kind == "meeting" else None
    out: dict[str, Any] = {"kind": kind, "note": note or None, "reason": None, "due_date": None,
                           "due_time": None, "value": None, "services": None}
    if kind == "follow_up":
        if d is None:
            raise CallInputError("Choose the day to call back.")
        if d < on:
            raise CallInputError("The follow-up day is in the past.")
        out["due_date"] = d
    elif kind == "meeting":
        if d is None:
            raise CallInputError("Choose the meeting day.")
        out["due_date"], out["due_time"] = d, t
    elif kind == "client":
        keys = [k for k in dict.fromkeys(services or []) if k in SERVICES]
        if not keys:
            raise CallInputError("Tick what they bought.")
        out["services"], out["value"] = ",".join(keys), _parse_value(value)
    elif kind == "not_interested":
        if reason not in NI_REASONS:
            raise CallInputError("Choose why they are not interested.")
        out["reason"] = reason
        if not current.next_is_final:  # first no: schedule the one more try
            d = d or on + timedelta(days=get_settings().call_retry_days)
            if d <= on:
                raise CallInputError("The 'one more try' day must be after today.")
            out["due_date"] = d
    elif kind == "do_not_call":
        if reason not in DNC_REASONS:
            raise CallInputError("Choose what the problem is.")
        out["reason"] = reason
    return out


def check_end(*, reason: str | None, ended_on: str | None, note: str | None, current: CallState,
              on: date, ended_as: str | None = None, require_client: bool = True) -> dict[str, Any]:
    """Validate "Stop work". Pure. On the call desk only clients can be stopped; picking a business
    on the Previous clients page (require_client=False) works for any business."""
    if current.customer == "former":
        raise CallInputError("Work is already stopped for this business. Change On-Hold / In-Active "
                             "on the Previous clients page.")
    if require_client and current.customer != "client":
        raise CallInputError("Stop work is only for businesses in the Clients tab.")
    if ended_as not in END_STATUS:
        raise CallInputError("Choose On-Hold or In-Active.")
    if reason not in END_REASONS:
        raise CallInputError("Choose why they stopped.")
    d = _parse_date(ended_on, "The end date") or on
    if d > on:
        raise CallInputError("The end date cannot be in the future.")
    if current.customer == "client" and current.client_since and d < current.client_since:
        raise CallInputError("The end date is before they became a client.")
    note = (note or "").strip()[:2000] or None
    return {"kind": "client_ended", "reason": reason, "due_date": d, "note": note, "ended_as": ended_as}


# ---------------------------------------------------------------------------- queries
async def _entries(s: AsyncSession, ids: list[UUID]) -> dict[UUID, list[Entry]]:
    out: dict[UUID, list[Entry]] = {i: [] for i in ids}
    if not ids:
        return out
    rows = (await s.scalars(select(m.CallActivity).where(m.CallActivity.business_id.in_(ids))
                            .order_by(m.CallActivity.created_at, m.CallActivity.id))).all()
    for r in rows:
        out[r.business_id].append(Entry(
            kind=r.kind, actor=r.actor, at=r.created_at, reason=r.reason, note=r.note,
            due_date=r.due_date, due_time=r.due_time, phone=r.phone_e164, value=r.value,
            services=tuple(x for x in (r.services or "").split(",") if x), ended_as=r.ended_as))
    return out


async def states(s: AsyncSession, ids: list[UUID],
                 list_status: dict[UUID, str] | None = None) -> dict[UUID, CallState]:
    on, ls = today(), list_status or {}
    return {i: derive(es, on, ls.get(i)) for i, es in (await _entries(s, ids)).items()}


async def state(s: AsyncSession, bid: UUID) -> CallState:
    return (await states(s, [bid]))[bid]


def work_order(rows: list[tuple[Brief, CallState]]) -> list[tuple[Brief, CallState]]:
    """Overdue/unlogged first, then fixes, then fresh businesses by opportunity, ..."""
    far = date.max
    return sorted(rows, key=lambda r: (
        r[1].rank,
        r[1].due_date or far if r[1].rank in (1, 5, 6, 7, 8, 9) else far,
        LEVEL_ORDER[r[0].level], -sum(f.weight for f in r[0].findings), r[0].name.lower()))


def off_call_list(prev: Any) -> bool:
    """Work stopped as In-Active (linked entry on the Previous clients list): not on the call list."""
    return prev is not None and prev.how == "linked" and prev.status == "inactive"


async def call_desk(s: AsyncSession, agency: str = "") -> list[tuple[Brief, CallState]]:
    from leadbeast.previous.service import match_map

    prev = await match_map(s)
    briefs = [b for b in await call_list(s, agency) if not off_call_list(prev.get(b.id))]
    linked = {bid: x.status for bid, x in prev.items() if x.how == "linked"}
    st = await states(s, [b.id for b in briefs], linked)
    for bid, x in st.items():
        x.previous = prev.get(bid)
    return work_order([(b, st[b.id]) for b in briefs])


async def state_with_previous(s: AsyncSession, bid: UUID) -> CallState:
    from leadbeast.previous.service import match_map

    p = (await match_map(s, only=bid)).get(bid)
    st = (await states(s, [bid], {bid: p.status} if p and p.how == "linked" else None))[bid]
    st.previous = p
    return st


async def desk_item(s: AsyncSession, bid: UUID, agency: str = "") -> tuple[Brief, CallState] | None:
    """One call-list row; None when the business is not (or no longer) on the call list."""
    b = await call_brief(s, bid, agency)
    if not b:
        return None
    st = await state_with_previous(s, bid)
    return None if off_call_list(st.previous) else (b, st)


def summary(rows: list[tuple[Brief, CallState]]) -> dict[str, int]:
    c: Counter[str] = Counter()
    for b, st in rows:
        c[st.group] += 1
        c["level_" + b.level] += 1
        c["not_contacted"] += st.status == "not_contacted" and not st.fixed and not st.customer
        c["due"] += st.group in ("follow", "meeting") and st.due
        c[st.group + "_due"] += st.due  # follow_due, meeting_due, client_due, onhold_due, ...
        c["unlogged"] += st.unlogged
        c["former"] += st.customer == "former"
        c["on_list"] += st.previous is not None  # tagged from the Previous clients list
    c["total"] = len(rows)
    return dict(c)


async def logged_today(s: AsyncSession) -> dict[str, int]:
    """Call results logged today (call desk time zone), per user."""
    start = datetime.combine(today(), time.min, tzinfo=tz())
    rows = (await s.execute(text(
        "select actor, count(*) from call_activity where created_at >= :start and kind <> 'dialed' "
        "group by actor order by 2 desc"), {"start": start})).all()
    return {a: int(n) for a, n in rows}


async def unlogged_for(s: AsyncSession, actor: str) -> list[tuple[UUID, str]]:
    """Businesses where this user pressed Call and has not logged the result."""
    rows = (await s.execute(text(
        "select x.business_id, b.canonical_name from ("
        "  select distinct on (business_id) business_id, kind, actor from call_activity"
        "  order by business_id, created_at desc, id desc) x "
        "join business b on b.id = x.business_id "
        "where x.kind = 'dialed' and x.actor = :a and b.status <> 'removed' "
        "order by b.canonical_name"), {"a": actor})).all()
    return [(r[0], r[1]) for r in rows]


# ---------------------------------------------------------------------------- writes
async def _business(s: AsyncSession, bid: UUID) -> m.Business:
    b = await s.get(m.Business, bid)
    if b is None or b.status == "removed":
        raise CallInputError("This business is not on the call list.")
    return b


async def _campaign_of(s: AsyncSession, bid: UUID) -> UUID | None:
    return await s.scalar(select(m.CampaignBusiness.campaign_id)
                          .where(m.CampaignBusiness.business_id == bid).limit(1))


async def _outcome(s: AsyncSession, bid: UUID, result: str, reason: str | None,
                   value: Decimal | None = None) -> None:
    from leadbeast.outreach.service import log_outcome

    await log_outcome(s, bid, await _campaign_of(s, bid), result, reason,
                      float(value) if value is not None else None)


async def record_dial(s: AsyncSession, bid: UUID, actor: str) -> None:
    """The Call button was pressed. Remembered until the caller logs what happened."""
    await _business(s, bid)
    st = await state(s, bid)
    if st.unlogged and st.dialed_by == actor:
        return
    s.add(m.CallActivity(business_id=bid, kind="dialed", actor=actor))


async def log_result(s: AsyncSession, bid: UUID, actor: str, kind: str, *,
                     reason: str | None = None, note: str | None = None,
                     due_date: str | None = None, due_time: str | None = None,
                     value: str | None = None, services: list[str] | None = None) -> CallState:
    await _business(s, bid)
    current = await state(s, bid)
    f = check_result(kind, reason=reason, note=note, due_date=due_date, due_time=due_time,
                     value=value, current=current, on=today(), services=services)
    s.add(m.CallActivity(business_id=bid, actor=actor, **f))
    if kind == "meeting":
        await _outcome(s, bid, "meeting", None)
    elif kind == "client":
        await _outcome(s, bid, "won", None, f["value"])
    elif kind == "not_interested" and current.next_is_final:
        await _outcome(s, bid, "lost", f["reason"])
    await s.flush()
    return await state(s, bid)


async def stop_work(s: AsyncSession, bid: UUID, actor: str, *, reason: str | None,
                    ended_on: str | None = None, note: str | None = None,
                    ended_as: str | None = None, source: str = "client_ended") -> CallState:
    """Stop work with any business: it goes on the Previous clients list. On-Hold stays on the call
    list with a restart call after 30 days; In-Active leaves the call list."""
    from leadbeast.previous.service import from_business

    await _business(s, bid)
    f = check_end(reason=reason, ended_on=ended_on, note=note, current=await state_with_previous(s, bid),
                  on=today(), ended_as=ended_as, require_client=source != "manual")
    s.add(m.CallActivity(business_id=bid, actor=actor, **f))
    await from_business(s, bid, f["ended_as"], actor,
                        f"Stopped work {f['due_date']:%d %b %Y}: {END_REASONS[f['reason']]}.", source=source)
    await s.flush()
    return await state_with_previous(s, bid)


end_client = stop_work  # older name


async def restart_work(s: AsyncSession, pid: UUID, actor: str) -> tuple[UUID, str]:
    """An On-Hold previous client restarted with us ("Active"): it becomes a client again on the
    call list (same services, check-in every 90 days) and leaves the Previous clients list.
    Only for entries that are on the call list. Returns (business id, name)."""
    from leadbeast.previous.service import PreviousClientError, get, match_map

    p = await get(s, pid)
    if p.status != "on_hold":
        raise PreviousClientError("Only an On-Hold client can be made Active.")
    bid = p.business_id or next((b for b, x in (await match_map(s)).items() if x.id == pid), None)
    b = await s.get(m.Business, bid) if bid else None
    if b is None or b.status == "removed":
        raise PreviousClientError(f"{p.name} is not on the call list, so it cannot be made Active yet.")
    st = await state_with_previous(s, b.id)
    s.add(m.CallActivity(business_id=b.id, kind="client", actor=actor,
                         services=",".join(st.services) or None,
                         note="Restarted work (Active) from the Previous clients page."))
    await _outcome(s, b.id, "won", "restarted")
    name = p.name
    await s.delete(p)
    await s.flush()
    return b.id, name


async def fix_issue(s: AsyncSession, bid: UUID, actor: str, resolution: str, *,
                    phone: str | None = None, note: str | None = None) -> CallState:
    """Resolve a "Do not call": correct the number, clear it, or confirm it for good."""
    b = await _business(s, bid)
    current = await state(s, bid)
    if current.group != "fix":
        raise CallInputError("There is no open do-not-call issue for this business.")
    if resolution not in FIX_CHOICES:
        raise CallInputError("Choose how the issue was fixed.")
    note = (note or "").strip()[:2000] or None
    new = None
    if resolution == "new_number":
        new = normalise_phone(phone)
        if not new:
            raise CallInputError("Enter a valid US phone number, e.g. (916) 555-0123.")
        brief = await call_brief(s, bid)
        old = brief.phone_tel if brief else ""
        if new == old:
            raise CallInputError("That is the same number we already have.")
        if old:  # stop showing the bad number; keep any email on the same contact row
            for c in (await s.scalars(select(m.Contact).where(
                    m.Contact.business_id == bid, m.Contact.phone_e164 == old))).all():
                if c.email:
                    c.phone_e164 = None
                else:
                    c.eligible = False
            note = f"Old number {old}." + (f" {note}" if note else "")
        if b.phone_e164 in (old, None):
            b.phone_e164 = new
        s.add(m.Contact(business_id=bid, phone_e164=new, channel_pref="phone", confidence="high",
                        eligible=True, source_url=f"call desk: corrected by {actor}"))
    elif resolution == "confirmed":
        from leadbeast.policy import suppression

        if current.reason == "asked_not_to_call":
            await suppression.add(s, "business", str(bid), "asked_not_to_call")
        await _outcome(s, bid, "lost", "do_not_call")
    s.add(m.CallActivity(business_id=bid, kind="fixed", reason=resolution, note=note,
                         phone_e164=new, actor=actor))
    await s.flush()
    return await state(s, bid)
