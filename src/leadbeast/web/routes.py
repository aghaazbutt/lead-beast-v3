"""HTML screens. Handlers only gather data from services and render; no business logic here."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from leadbeast.api.auth import COOKIE, User, current_user, make_session_cookie, verify_password
from leadbeast.audit.report import HtmlPdfRenderer
from leadbeast.calls import activity as calls
from leadbeast.calls.brief import FB_TEXT
from leadbeast.core.config import get_settings
from leadbeast.core.db import DB
from leadbeast.core.errors import LeadBeastError
from leadbeast.db import models as m
from leadbeast.market.queries import (
    EXPORT_COLUMNS,
    OpportunityFilter,
    approval_queue,
    business_view,
    export_rows,
    market_summary,
    opportunities,
    removed_businesses,
    sources_view,
)
from leadbeast.outreach import service as outreach
from leadbeast.packs import service as packs
from leadbeast.packs.schema import Offer
from leadbeast.previous import service as previous
from leadbeast.social.reachable import reachable, reachable_count
from leadbeast.web.render import TEMPLATES, audit_context

router = APIRouter()


UNREAD_ALERT = ("pending", "held", "sent", "digested")


async def page_user(request: Request, user: User = Depends(current_user),
                    s: AsyncSession = DB) -> User:
    """current_user, plus the sidebar badge counts for full-page renders."""
    if s is not None and not request.headers.get("hx-request"):
        request.state.nav = {
            "alerts": int(await s.scalar(select(func.count()).select_from(m.PanicAlert)
                                         .where(m.PanicAlert.status.in_(UNREAD_ALERT))) or 0),
            "approvals": int(await s.scalar(select(func.count()).select_from(m.OutreachDraft)
                                            .where(m.OutreachDraft.status == "draft")) or 0),
            "reachable": await reachable_count(s),
            "unlogged": await calls.unlogged_for(s, user.username),
        }
    return user


def page(request: Request, name: str, user: User | None = None, **ctx: Any) -> HTMLResponse:
    nav = getattr(request.state, "nav", {"alerts": 0, "approvals": 0})
    return TEMPLATES.TemplateResponse(request, name, {"user": user, "path": request.url.path,
                                                      "nav": nav, **ctx})


@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request) -> HTMLResponse:
    return page(request, "login.html")


@router.post("/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...),
                s: AsyncSession = DB) -> Response:
    u = await s.scalar(select(m.AppUser).where(m.AppUser.username == username))
    if u is None or not verify_password(password, u.password_hash):
        return page(request, "login.html", error="Wrong username or password.")
    r = RedirectResponse("/calls", status_code=303)
    r.set_cookie(COOKIE, make_session_cookie(u.username), httponly=True, samesite="lax",
                 secure=get_settings().environment == "production", max_age=60 * 60 * 24 * 7)
    return r


@router.post("/logout")
async def logout() -> Response:
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie(COOKIE)
    return r


@router.get("/")
async def home() -> Response:
    return RedirectResponse("/calls")


@router.get("/opportunities", response_class=HTMLResponse)
async def opportunities_page(request: Request, campaign: UUID | None = None,
                             cls: str | None = None, gap: str | None = None,
                             q: str | None = None, s: AsyncSession = DB,
                             user: User = Depends(page_user)) -> HTMLResponse:
    rows = await opportunities(s, OpportunityFilter(campaign, cls or None, gap or None, None,
                                                    q or None, 200))
    f = {"campaign": campaign, "cls": cls, "gap": gap, "q": q}
    if request.headers.get("hx-request"):
        return page(request, "_opps_rows.html", user, rows=rows, f=f)
    camps = (await s.scalars(select(m.Campaign).order_by(m.Campaign.created_at.desc()))).all()
    return page(request, "opportunities.html", user, rows=rows, campaigns=camps, f=f,
                summary=await market_summary(s, campaign))


@router.get("/business/{bid}", response_class=HTMLResponse)
async def business_page(request: Request, bid: UUID, s: AsyncSession = DB,
                        user: User = Depends(page_user)) -> HTMLResponse:
    v = await business_view(s, bid)
    if v is None:
        raise HTTPException(404)
    tpl = "_business_panel.html" if request.headers.get("hx-request") else "business.html"
    cust = await calls.state_with_previous(s, bid)
    return page(request, tpl, user, v=v, cust=cust, off_list=calls.off_call_list(cust.previous))


@router.post("/drafts/{did}/decision", response_class=HTMLResponse)
async def draft_decision(request: Request, did: UUID, decision: str = Form(...),
                         edited_body: str | None = Form(None),
                         s: AsyncSession = DB,
                         user: User = Depends(current_user)) -> HTMLResponse:
    if not user.can("approver"):
        raise HTTPException(403)
    try:
        d = await outreach.decide(s, did, user.username, decision, edited_body)
        msg, ok = f"Draft {d.status}.", True
    except LeadBeastError as e:
        msg, ok = str(e), False
    return page(request, "_flash.html", user, msg=msg, ok=ok)


@router.post("/business/{bid}/mystery", response_class=HTMLResponse)
async def mystery(request: Request, bid: UUID, searched: bool = Form(False),
                  called: bool = Form(False), site_opened: bool = Form(False),
                  passed: bool = Form(False), notes: str = Form(""),
                  s: AsyncSession = DB,
                  user: User = Depends(current_user)) -> HTMLResponse:
    if not user.can("approver"):
        raise HTTPException(403)
    await outreach.record_mystery_check(s, bid, user.username, searched=searched, called=called,
                                        site_opened=site_opened, passed=passed, notes=notes)
    return page(request, "_flash.html", user, msg="Mystery check recorded.", ok=True)


async def _set_status(s: AsyncSession, bid: UUID, status: str) -> m.Business:
    b = await s.get(m.Business, bid)
    if b is None:
        raise HTTPException(404)
    b.status = status
    return b


@router.post("/business/{bid}/remove")
async def remove_business(request: Request, bid: UUID, s: AsyncSession = DB,
                          user: User = Depends(current_user)) -> Response:
    """Hide a business from every screen and export. Its evidence history is kept, so it can be
    restored from Settings."""
    if not user.can("operator"):
        raise HTTPException(403)
    await _set_status(s, bid, "removed")
    if request.headers.get("hx-request"):
        r = Response(status_code=204)
        r.headers["HX-Redirect"] = "/opportunities"
        return r
    return RedirectResponse("/opportunities", status_code=303)


@router.post("/business/{bid}/restore")
async def restore_business(bid: UUID, s: AsyncSession = DB,
                           user: User = Depends(current_user)) -> Response:
    if not user.can("operator"):
        raise HTTPException(403)
    await _set_status(s, bid, "active")
    return RedirectResponse("/settings", status_code=303)


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, s: AsyncSession = DB,
                        user: User = Depends(page_user)) -> HTMLResponse:
    camps = (await s.scalars(select(m.Campaign).order_by(m.Campaign.created_at.desc()))).all()
    visible = len(await export_rows(s))
    return page(request, "settings.html", user, removed=await removed_businesses(s),
                campaigns=camps, visible=visible)


@router.get("/export/businesses.csv")
async def export_businesses(campaign: UUID | None = None, s: AsyncSession = DB,
                            user: User = Depends(current_user)) -> Response:
    import csv
    import io

    from leadbeast.core.clock import now

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(EXPORT_COLUMNS)
    w.writerows(await export_rows(s, campaign))
    name = f"leadbeast-businesses-{now().strftime('%Y-%m-%d')}.csv"
    # BOM so Excel opens accented names (e.g. Caffé) correctly
    return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/approvals", response_class=HTMLResponse)
async def approvals(request: Request, s: AsyncSession = DB,
                    user: User = Depends(page_user)) -> HTMLResponse:
    return page(request, "approvals.html", user, items=await approval_queue(s))


@router.get("/campaigns/new", response_class=HTMLResponse)
async def campaign_new(request: Request, user: User = Depends(page_user),
                       s: AsyncSession = DB) -> HTMLResponse:
    offers = (await s.scalars(select(m.Offer).order_by(m.Offer.created_at.desc()))).all()
    return page(request, "campaign_new.html", user, offers=offers)


@router.post("/campaigns/new", response_class=HTMLResponse)
async def campaign_create(
    request: Request, name: str = Form(...), area: str = Form(...),
    pack: str = Form("visibility_gap"), offer_id: str = Form(""), offer_name: str = Form(""),
    monthly_fee: float = Form(0), value_low: float = Form(0), value_high: float = Form(0),
    budget_cap: float = Form(0), s: AsyncSession = DB,
    user: User = Depends(page_user),
) -> Response:
    if not user.can("operator"):
        raise HTTPException(403)
    try:
        if offer_id:
            oid = UUID(offer_id)
        else:
            o = Offer(name=offer_name, monthly_fee=monthly_fee, customer_value_low=value_low,
                      customer_value_high=value_high,
                      service_fit_profile={"A": 90, "B": 80, "C": 65, "D": 55})
            oid = (await packs.create_offer(s, o)).id
        c = await packs.create_campaign(s, name=name, offer_id=oid, pack_name=pack, area=area,
                                        budget_cap=int(budget_cap * 100))
    except (LeadBeastError, ValueError) as e:
        offers = (await s.scalars(select(m.Offer))).all()
        return page(request, "campaign_new.html", user, offers=offers, error=str(e))
    return RedirectResponse(f"/campaigns/{c.id}", status_code=303)


@router.get("/campaigns/{cid}", response_class=HTMLResponse)
async def campaign_page(request: Request, cid: UUID, s: AsyncSession = DB,
                        user: User = Depends(page_user)) -> HTMLResponse:
    from leadbeast.intel.payback import payback

    c = await s.get(m.Campaign, cid)
    if c is None:
        raise HTTPException(404)
    offer = await s.get(m.Offer, c.offer_id)
    pk = await s.get(m.Pack, c.pack_id)
    assert offer is not None and pk is not None
    pb = payback(packs.offer_domain(offer))
    return page(request, "campaign.html", user, c=c, offer=offer, pack=pk, payback=pb,
                summary=await market_summary(s, cid))


@router.get("/market", response_class=HTMLResponse)
async def market_page(request: Request, s: AsyncSession = DB,
                      user: User = Depends(page_user)) -> HTMLResponse:
    return page(request, "market.html", user, m=await market_summary(s))


@router.get("/sources", response_class=HTMLResponse)
async def sources_page(request: Request, s: AsyncSession = DB,
                       user: User = Depends(page_user)) -> HTMLResponse:
    return page(request, "sources.html", user, v=await sources_view(s))


@router.get("/alerts", response_class=HTMLResponse)
async def alerts_page(request: Request, s: AsyncSession = DB,
                      user: User = Depends(page_user)) -> HTMLResponse:
    alerts = (await s.execute(select(m.PanicAlert, m.Business.canonical_name).join(
        m.Business, m.Business.id == m.PanicAlert.business_id)
        .order_by(m.PanicAlert.created_at.desc()).limit(100))).all()
    watches = (await s.scalars(select(m.PanicWatch).order_by(m.PanicWatch.created_at))).all()
    return page(request, "alerts.html", user, alerts=alerts, watches=watches)


@router.get("/reachable", response_class=HTMLResponse)
async def reachable_page(request: Request, campaign: str | None = None,
                         s: AsyncSession = DB,
                         user: User = Depends(page_user)) -> HTMLResponse:
    cid = UUID(campaign) if campaign else None
    data = await reachable(s, cid)
    camps = (await s.scalars(select(m.Campaign).order_by(m.Campaign.created_at.desc()))).all()
    return page(request, "reachable.html", user, r=data, campaigns=camps, campaign=cid)


CALL_CTX = {"FB_TEXT": FB_TEXT, "STATUS_LABELS": calls.STATUS_LABELS, "LOGGABLE": calls.LOGGABLE,
            "NI_REASONS": calls.NI_REASONS, "DNC_REASONS": calls.DNC_REASONS,
            "FIX_CHOICES": calls.FIX_CHOICES, "GROUPS": calls.GROUPS,
            "END_REASONS": calls.END_REASONS, "DUE_WORDS": calls.DUE_WORDS,
            "SERVICE_NAMES": calls.SERVICE_NAMES}


@router.get("/calls", response_class=HTMLResponse)
async def calls_page(request: Request, ok: str = "", err: str = "", s: AsyncSession = DB,
                     user: User = Depends(page_user)) -> HTMLResponse:
    rows = await calls.call_desk(s, get_settings().operator_name)
    trades = sorted({b.trade for b, _ in rows if b.trade})
    return page(request, "calls.html", user, rows=rows, trades=trades, sum=calls.summary(rows),
                today_counts=await calls.logged_today(s), today=calls.today(),
                ok=ok[:300], err=err[:300], **CALL_CTX)


@router.get("/calls/{bid}", response_class=HTMLResponse)
async def call_brief_page(request: Request, bid: UUID, err: str = "", ok: str = "",
                          s: AsyncSession = DB,
                          user: User = Depends(page_user)) -> HTMLResponse:
    rows = await calls.call_desk(s, get_settings().operator_name)  # same order as the list
    i = next((n for n, (b, _) in enumerate(rows) if b.id == bid), None)
    if i is None:
        raise HTTPException(404)
    b, st = rows[i]
    agency = get_settings().operator_name
    script = calls.customer_script(b, st, agency) if st.customer else b.script
    offers = calls.upsell(b, st) if st.customer == "client" else b.services
    return page(request, "call_brief.html", user, b=b, st=st, today=calls.today(),
                script=script, offers=offers,
                prev=rows[i - 1][0] if i > 0 else None,
                next=rows[i + 1][0] if i + 1 < len(rows) else None,
                pos=i + 1, total=len(rows), err=err[:300], ok=ok[:300], **CALL_CTX)


async def _after_call_update(request: Request, s: AsyncSession, user: User, bid: UUID,
                             err: str, ok: str, then: str) -> Response:
    """htmx (call list): re-render the business's rows in place. Plain form (brief): redirect."""
    if request.headers.get("hx-request"):
        item = await calls.desk_item(s, bid, get_settings().operator_name)
        if item is None:
            raise HTTPException(404)
        return page(request, "_call_item.html", user, b=item[0], st=item[1], err=err, ok=ok,
                    open=bool(err), today=calls.today(), **CALL_CTX)
    if err:
        return RedirectResponse(f"/calls/{bid}?{urlencode({'err': err})}#log", status_code=303)
    try:
        target = UUID(then) if then else None
    except ValueError:
        target = None
    dest = f"/calls/{target}" if target else f"/calls/{bid}"
    return RedirectResponse(f"{dest}?{urlencode({'ok': ok})}", status_code=303)


@router.post("/calls/{bid}/log")
async def call_log(request: Request, bid: UUID, kind: str = Form(""), reason: str = Form(""),
                   note: str = Form(""), due_date: str = Form(""), due_time: str = Form(""),
                   value: str = Form(""), then: str = Form(""),
                   service: list[str] = Form([]),
                   s: AsyncSession = DB,
                   user: User = Depends(current_user)) -> Response:
    """Any signed-in user (callers included) can log what happened on a call."""
    err, ok = "", ""
    try:
        st = await calls.log_result(s, bid, user.username, kind, reason=reason, note=note,
                                    due_date=due_date, due_time=due_time, value=value,
                                    services=service)
        ok = f"Saved: {st.label}."
    except calls.CallInputError as e:
        err = str(e)
    return await _after_call_update(request, s, user, bid, err, ok, "" if err else then)


@router.post("/calls/{bid}/fix")
async def call_fix(request: Request, bid: UUID, resolution: str = Form(""), phone: str = Form(""),
                   note: str = Form(""), s: AsyncSession = DB,
                   user: User = Depends(current_user)) -> Response:
    err, ok = "", ""
    try:
        st = await calls.fix_issue(s, bid, user.username, resolution, phone=phone, note=note)
        ok = f"Saved: {st.label}."
    except calls.CallInputError as e:
        err = str(e)
    return await _after_call_update(request, s, user, bid, err, ok, "")


@router.post("/calls/{bid}/end")
async def call_end(request: Request, bid: UUID, reason: str = Form(""), ended_on: str = Form(""),
                   note: str = Form(""), ended_as: str = Form(""), back: str = Form("brief"),
                   s: AsyncSession = DB,
                   user: User = Depends(current_user)) -> Response:
    """Stop work with any business: onto the Previous clients list. Admins only.
    On-Hold stays on the call list; In-Active leaves it (shown on the Previous clients page)."""
    if not user.can("approver"):
        raise HTTPException(403, "only an admin can stop work with a business")
    here = "/calls" if back == "list" else f"/calls/{bid}"
    try:
        st = await calls.stop_work(s, bid, user.username, reason=reason, ended_on=ended_on,
                                   note=note, ended_as=ended_as)
    except calls.CallInputError as e:
        return RedirectResponse(f"{here}?{urlencode({'err': str(e)})}", status_code=303)
    b = await s.get(m.Business, bid)
    name = b.canonical_name if b else "The business"
    if calls.off_call_list(st.previous):
        msg = f"{name}: work stopped (In-Active). Moved to Previous clients and off the call list."
        return RedirectResponse(f"/previous?{urlencode({'q': name, 'ok': msg})}", status_code=303)
    msg = f"{name}: work stopped (On-Hold). Added to Previous clients; restart call in 30 days."
    return RedirectResponse(f"{here}?{urlencode({'ok': msg})}", status_code=303)


@router.post("/calls/{bid}/dial", status_code=204)
async def call_dial(bid: UUID, s: AsyncSession = DB,
                    user: User = Depends(current_user)) -> Response:
    """Sent by the Call button. The business stays flagged until its result is logged."""
    try:
        await calls.record_dial(s, bid, user.username)
    except calls.CallInputError as e:
        raise HTTPException(404) from e
    return Response(status_code=204)


# ------------------------------------------------------------------ previous clients
@router.get("/previous", response_class=HTMLResponse)
async def previous_page(request: Request, q: str = "", status: str = "", show: str = "",
                        err: str = "", ok: str = "", s: AsyncSession = DB,
                        user: User = Depends(page_user)) -> HTMLResponse:
    show = show if show in previous.SHOW else ""
    rows, counts = await previous.listing(s, q, status, show)
    picks = await previous.call_list_choices(s) if user.can("approver") else []
    return page(request, "previous.html", user, rows=rows, counts=counts, q=q, status=status, picks=picks,
                show=show, SHOW=previous.SHOW, END_REASONS=calls.END_REASONS, err=err[:300], ok=ok[:300])


def _back_to_list(q: str, status: str, show: str = "", **msg: str) -> RedirectResponse:
    params = {k: v for k, v in {"q": q, "status": status, "show": show, **msg}.items() if v}
    return RedirectResponse("/previous" + (f"?{urlencode(params)}" if params else ""), status_code=303)


def _admin(user: User) -> None:
    if not user.can("approver"):
        raise HTTPException(403, "only an admin can change the previous clients list")


@router.post("/previous/add")
async def previous_add(name: str = Form(""), website: str = Form(""), status: str = Form(""),
                       note: str = Form(""), business_id: str = Form(""), reason: str = Form(""),
                       s: AsyncSession = DB,
                       user: User = Depends(current_user)) -> Response:
    """Add by hand: either pick a business from the call list, or type a name and website."""
    _admin(user)
    try:
        if business_id:
            try:
                bid = UUID(business_id)
            except ValueError as e:
                raise previous.PreviousClientError("Pick a business from the call list.") from e
            try:
                st = await calls.stop_work(s, bid, user.username, reason=reason or "other",
                                           ended_as=status, note=note, source="manual")
            except calls.CallInputError as e:
                raise previous.PreviousClientError(str(e)) from e
            b = await s.get(m.Business, bid)
            name = b.canonical_name if b else "the business"
            where = ("Off the call list (In-Active)." if calls.off_call_list(st.previous)
                     else "Still on the call list, On hold, restart call in 30 days.")
            return _back_to_list(name, "", ok=f"Added {name} from the call list. {where}")
        p = await previous.add(s, user.username, name=name, website=website, status=status, note=note)
    except previous.PreviousClientError as e:
        return _back_to_list("", "", err=str(e))
    msg = f"Added {p.name}." + (" Website could not be read: " + (p.crawl_note or "")
                                if p.crawl_status == "not_readable" and p.website else "")
    return _back_to_list(p.name, "", ok=msg)


@router.post("/previous/{pid}/edit")
async def previous_edit(pid: UUID, status: str = Form(""), note: str = Form(""),
                        q: str = Form(""), filt: str = Form(""), show: str = Form(""),
                        s: AsyncSession = DB,
                        user: User = Depends(current_user)) -> Response:
    _admin(user)
    try:
        await previous.set_status(s, pid, status)
        p = await previous.set_note(s, pid, note)
    except previous.PreviousClientError as e:
        return _back_to_list(q, filt, show, err=str(e))
    return _back_to_list(q, filt, show, ok=f"Saved {p.name}.")


@router.post("/previous/{pid}/reread")
async def previous_reread(pid: UUID, q: str = Form(""), filt: str = Form(""), show: str = Form(""),
                          s: AsyncSession = DB,
                          user: User = Depends(current_user)) -> Response:
    _admin(user)
    try:
        p = await previous.reread(s, pid)
    except previous.PreviousClientError as e:
        return _back_to_list(q, filt, show, err=str(e))
    msg = (f"Website read for {p.name}." if p.crawl_status == "ok"
           else f"Could not read {p.name}'s website: {p.crawl_note}")
    return _back_to_list(q, filt, show, ok=msg)


@router.post("/previous/{pid}/convert")
async def previous_convert(pid: UUID, to: str = Form(""), q: str = Form(""), filt: str = Form(""),
                           show: str = Form(""), s: AsyncSession = DB,
                           user: User = Depends(current_user)) -> Response:
    """One click on an On-Hold entry: Active (client again on the call list, off this list),
    In-Active (off the call list), or back to On-Hold."""
    _admin(user)
    try:
        if to == "active":
            bid, name = await calls.restart_work(s, pid, user.username)
            msg = f"{name} is Active again: back on the call list as a client, removed from Previous clients."
            return RedirectResponse(f"/calls/{bid}?{urlencode({'ok': msg})}", status_code=303)
        p = await previous.set_status(s, pid, to)
    except previous.PreviousClientError as e:
        return _back_to_list(q, filt, show, err=str(e))
    where = {"inactive": "In-Active: off the call list" if p.business_id else "In-Active",
             "on_hold": "On-Hold"}[p.status]
    return _back_to_list(q, filt, show, ok=f"{p.name} is now {where}.")


@router.post("/previous/{pid}/back")
async def previous_back(pid: UUID, q: str = Form(""), filt: str = Form(""), show: str = Form(""),
                        s: AsyncSession = DB, user: User = Depends(current_user)) -> Response:
    """Put a business whose work was stopped back on the call list (the entry stays here)."""
    _admin(user)
    try:
        p = await previous.back_to_call_list(s, pid)
    except previous.PreviousClientError as e:
        return _back_to_list(q, filt, show, err=str(e))
    return _back_to_list(q, filt, show, ok=f"{p.name} is back on the call list.")


@router.post("/previous/{pid}/remove")
async def previous_remove(pid: UUID, q: str = Form(""), filt: str = Form(""), show: str = Form(""),
                          s: AsyncSession = DB,
                          user: User = Depends(current_user)) -> Response:
    _admin(user)
    try:
        name = await previous.remove(s, pid)
    except previous.PreviousClientError as e:
        return _back_to_list(q, filt, show, err=str(e))
    return _back_to_list(q, filt, show, ok=f"Removed {name} from the list.")


@router.get("/report/{aid}", response_class=HTMLResponse)
async def report(aid: str, s: AsyncSession = DB,
                 user: User = Depends(current_user)) -> Response:
    pdf = aid.endswith(".pdf")
    a = await s.get(m.Audit, UUID(aid.removesuffix(".pdf")))
    if a is None:
        raise HTTPException(404)
    ctx = await audit_context(s, a)
    r = HtmlPdfRenderer()
    if pdf:
        try:
            return Response(r.pdf(ctx), media_type="application/pdf")
        except RuntimeError as e:
            raise HTTPException(501, str(e)) from e
    return HTMLResponse(r.html(ctx))
