from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from leadbeast.calls.activity import (
    CallInputError,
    CallState,
    Entry,
    check_end,
    check_result,
    customer_script,
    derive,
    upsell,
    work_order,
)
from leadbeast.calls.brief import build_brief
from leadbeast.web.render import calldate, clock

TODAY = date(2026, 11, 20)
T0 = datetime(2026, 11, 1, 17, 0, tzinfo=UTC)


def e(kind, n=0, **kw):
    return Entry(kind=kind, actor=kw.pop("actor", "senior"), at=T0 + timedelta(hours=n), **kw)


def chk(kind, current=None, **kw):
    args = {"reason": None, "note": None, "due_date": None, "due_time": None, "value": None} | kw
    return check_result(kind, current=current or CallState(), on=TODAY, **args)


# ------------------------------------------------------------------ derive
def test_no_log_means_not_contacted():
    st = derive([], TODAY)
    assert (st.status, st.group, st.attempts, st.unlogged) == ("not_contacted", "todo", 0, False)
    assert st.label == "Not contacted"


def test_pressing_call_flags_until_a_result_is_logged():
    st = derive([e("dialed")], TODAY)
    assert st.unlogged and st.dialed_by == "senior" and st.status == "not_contacted"
    assert st.rank == 0  # top of the list
    st = derive([e("dialed"), e("no_answer", 1)], TODAY)
    assert not st.unlogged and st.status == "no_answer" and st.attempts == 1


def test_follow_up_due_today_and_overdue():
    st = derive([e("follow_up", due_date=TODAY)], TODAY)
    assert st.group == "follow" and st.due_today and not st.overdue and st.rank == 1
    st = derive([e("follow_up", due_date=TODAY - timedelta(days=2))], TODAY)
    assert st.overdue and st.rank == 1
    st = derive([e("follow_up", due_date=TODAY + timedelta(days=3))], TODAY)
    assert not st.due and st.rank == 5


def test_meeting_keeps_date_and_time():
    st = derive([e("meeting", due_date=TODAY + timedelta(days=1), due_time=time(14, 30))], TODAY)
    assert (st.group, st.due_time, st.label) == ("meeting", time(14, 30), "Meeting scheduled")


def test_not_interested_gets_one_more_try_then_closes():
    first = derive([e("not_interested", reason="no_budget", due_date=TODAY + timedelta(days=30))], TODAY)
    assert first.group == "follow" and not first.final and first.next_is_final
    assert first.label == "Not interested, one more try"
    second = derive([e("not_interested", reason="no_budget", due_date=TODAY - timedelta(days=1)),
                     e("not_interested", 1, reason="has_provider")], TODAY)
    assert second.group == "closed" and second.final and second.due_date is None
    assert second.label == "Not interested, closed"


def test_client_stays_in_list_as_client():
    st = derive([e("no_answer"), e("client", 1, value=Decimal("1500"), services=("website",))], TODAY)
    assert st.group == "client" and st.attempts == 2 and st.customer == "client"


def test_do_not_call_needs_fix_then_fix_paths():
    dnc = e("do_not_call", reason="wrong_number")
    st = derive([dnc], TODAY)
    assert st.group == "fix" and st.reason_label == "Wrong number" and st.rank == 2
    fixed = derive([dnc, e("fixed", 1, reason="new_number", phone="+19165550123")], TODAY)
    assert fixed.group == "todo" and fixed.fixed == "new_number" and fixed.label == "Fixed, ready to call"
    confirmed = derive([e("do_not_call", reason="asked_not_to_call"), e("fixed", 1, reason="confirmed")],
                       TODAY)
    assert confirmed.group == "closed" and confirmed.label == "Do not call (confirmed)"


def test_history_is_newest_first():
    st = derive([e("no_answer"), e("follow_up", 1, due_date=TODAY)], TODAY)
    assert [h.kind for h in st.history] == ["follow_up", "no_answer"]


# ------------------------------------------------------------------ input checks
def test_result_must_be_known():
    with pytest.raises(CallInputError):
        chk("dialed")
    with pytest.raises(CallInputError):
        chk("")


def test_follow_up_needs_a_future_or_today_date():
    with pytest.raises(CallInputError, match="day to call back"):
        chk("follow_up")
    with pytest.raises(CallInputError, match="past"):
        chk("follow_up", due_date="2026-11-19")
    assert chk("follow_up", due_date="2026-11-20")["due_date"] == TODAY
    with pytest.raises(CallInputError, match="valid date"):
        chk("follow_up", due_date="next week")


def test_meeting_needs_a_day_time_optional():
    with pytest.raises(CallInputError):
        chk("meeting")
    out = chk("meeting", due_date="2026-11-25", due_time="15:00")
    assert out["due_date"] == date(2026, 11, 25) and out["due_time"] == time(15)


def test_not_interested_needs_reason_and_defaults_retry_date():
    with pytest.raises(CallInputError, match="why"):
        chk("not_interested")
    out = chk("not_interested", reason="no_budget")
    assert out["due_date"] == TODAY + timedelta(days=30)
    # second no: no retry date
    prior = derive([e("not_interested", reason="no_budget", due_date=TODAY)], TODAY)
    assert chk("not_interested", current=prior, reason="other")["due_date"] is None


def test_do_not_call_needs_a_problem():
    with pytest.raises(CallInputError):
        chk("do_not_call", reason="because")
    assert chk("do_not_call", reason="disconnected")["reason"] == "disconnected"


def test_client_needs_what_they_bought_and_parses_value():
    with pytest.raises(CallInputError, match="Tick what they bought"):
        chk("client")
    with pytest.raises(CallInputError, match="Tick"):
        chk("client", services=["teleportation"])
    out = chk("client", value="$1,500", services=["website", "seo", "website"])
    assert out["value"] == Decimal("1500") and out["services"] == "website,seo"
    assert chk("client", services=["ads"])["value"] is None
    with pytest.raises(CallInputError):
        chk("client", value="lots", services=["ads"])
    with pytest.raises(CallInputError):
        chk("client", value="-5", services=["ads"])


def test_fields_not_used_by_a_result_are_dropped():
    out = chk("no_answer", reason="no_budget", due_date="2026-12-01", value="10", note="  rang out ")
    assert out == {"kind": "no_answer", "note": "rang out", "reason": None, "due_date": None,
                   "due_time": None, "value": None, "services": None}


# ------------------------------------------------------------------ ordering and wording
def _brief(name, level_findings=()):
    b = build_brief({"id": uuid4(), "name": name, "trade": "plumbing", "address": {},
                     "website": "", "phone": "+17145550100"}, {}, [], "", TODAY)
    return b


def test_work_order_puts_unlogged_and_due_first_closed_last():
    b = [_brief(n) for n in ("A", "B", "C", "D", "E")]
    rows = [
        (b[0], derive([e("client")], TODAY)),
        (b[1], derive([], TODAY)),
        (b[2], derive([e("follow_up", due_date=TODAY)], TODAY)),
        (b[3], derive([e("dialed")], TODAY)),
        (b[4], derive([e("do_not_call", reason="other")], TODAY)),
    ]
    assert [r[0].name for r in work_order(rows)] == ["D", "C", "E", "B", "A"]


def test_date_and_clock_wording():
    assert calldate(TODAY, TODAY) == "today"
    assert calldate(TODAY + timedelta(days=1), TODAY) == "tomorrow"
    assert calldate(date(2026, 12, 5), TODAY) == "Sat 5 Dec"
    assert calldate(date(2027, 1, 5), TODAY) == "Tue 5 Jan 2027"
    assert clock(time(9, 5)) == "9:05 AM" and clock(time(14, 30)) == "2:30 PM"


# ------------------------------------------------------------------ current and former clients
SIGNED = date(2026, 8, 1)


def at_day(d, hour=17):
    return datetime(d.year, d.month, d.day, hour, tzinfo=UTC)


def signed(*more):
    return [Entry("client", "senior", at_day(SIGNED), services=("website",)), *more]


def ended_entry(d, reason="price", ended_as="inactive"):
    return Entry("client_ended", "admin", at_day(d), reason=reason, due_date=d, ended_as=ended_as)


def test_new_client_gets_a_check_in_90_days_after_signing():
    st = derive(signed(), TODAY)
    assert (st.customer, st.group, st.label, st.client_since) == ("client", "client", "Client", SIGNED)
    assert st.due_kind == "check_in" and st.due_date == SIGNED + timedelta(days=90)
    early = derive(signed(), SIGNED + timedelta(days=30))
    assert not early.due and early.rank == 8  # not due yet: below prospects
    later = derive(signed(), SIGNED + timedelta(days=95))
    assert later.overdue and later.rank == 1


def test_check_in_resets_the_clock_and_no_answer_keeps_it_due():
    done = derive(signed(Entry("check_in", "senior", at_day(date(2026, 11, 1)))), TODAY)
    assert done.due_date == date(2026, 11, 1) + timedelta(days=90) and not done.due
    day = SIGNED + timedelta(days=91)
    missed = derive(signed(Entry("no_answer", "senior", at_day(day))), day)
    assert missed.due and missed.group == "client"


def test_client_can_buy_more_services_and_choices_change():
    st = derive(signed(Entry("client", "senior", at_day(date(2026, 10, 1)), services=("social", "website"))),
                TODAY)
    assert st.services == ["website", "social"] and st.client_since == SIGNED
    keys = dict(st.choices)
    assert "check_in" in keys and "not_interested" not in keys
    assert keys["client"] == "Bought another service"
    with pytest.raises(CallInputError):
        chk("not_interested", current=st, reason="no_budget")
    assert chk("check_in", current=st)["kind"] == "check_in"
    with pytest.raises(CallInputError):  # check-in is only for clients
        chk("check_in")


def test_on_hold_gets_a_restart_call_after_30_days():
    ended = date(2026, 11, 1)
    st = derive(signed(ended_entry(ended, ended_as="on_hold")), TODAY)
    assert (st.customer, st.group, st.label, st.end_status_label) == ("former", "onhold", "On hold", "On-Hold")
    assert st.due_kind == "restart" and st.due_date == ended + timedelta(days=30) and not st.due
    assert st.rank == 7
    due = derive(signed(ended_entry(ended, ended_as="on_hold")), ended + timedelta(days=31))
    assert due.overdue and due.rank == 1
    assert dict(st.choices)["client"] == "Signed up again"


def test_in_active_gets_no_reminder():
    st = derive(signed(ended_entry(date(2026, 10, 1))), TODAY)
    assert (st.group, st.label, st.end_status_label) == ("previous", "Previous client", "In-Active")
    assert st.due_date is None and st.rank == 9
    # a date the caller sets still counts
    fu = derive(signed(ended_entry(date(2026, 10, 1)),
                       Entry("follow_up", "senior", at_day(TODAY), due_date=TODAY)), TODAY)
    assert fu.group == "previous" and fu.due_today and fu.rank == 1


def test_old_rows_without_on_hold_count_as_in_active():
    st = derive(signed(Entry("client_ended", "admin", at_day(TODAY), reason="price", due_date=TODAY)), TODAY)
    assert st.group == "previous" and st.end_status == "inactive"


def test_business_closed_never_gets_a_reminder_even_on_hold():
    st = derive(signed(ended_entry(TODAY, "closed", "on_hold")), TODAY)
    assert st.group == "previous" and st.due_date is None


def test_on_hold_says_no_one_more_try_then_previous():
    base = signed(ended_entry(date(2026, 9, 1), "competitor", "on_hold"))
    first = derive([*base, Entry("not_interested", "senior", at_day(TODAY), reason="has_provider",
                                 due_date=TODAY + timedelta(days=30))], TODAY)
    assert first.group == "onhold" and first.due_kind == "retry" and first.next_is_final
    second = derive([*base,
                     Entry("not_interested", "senior", at_day(TODAY), reason="has_provider", due_date=TODAY),
                     Entry("not_interested", "senior", at_day(TODAY, 18), reason="other")], TODAY)
    assert second.group == "previous" and second.final


def test_not_interested_before_signing_does_not_count_after():
    st = derive([Entry("not_interested", "senior", at_day(date(2026, 6, 1)), reason="no_budget",
                       due_date=date(2026, 7, 1)), *signed(), ended_entry(date(2026, 10, 1))], TODAY)
    assert st.ni_count == 0 and not st.next_is_final


def test_signing_again_makes_them_a_current_client():
    st = derive(signed(ended_entry(date(2026, 9, 1)),
                       Entry("client", "senior", at_day(TODAY), services=("seo",))), TODAY)
    assert st.customer == "client" and st.client_since == TODAY and st.services == ["seo"]


def test_end_checks():
    client = derive(signed(), TODAY)

    def end(**kw):
        args = {"reason": "price", "ended_on": None, "note": None, "current": client, "on": TODAY,
                "ended_as": "on_hold"} | kw
        return check_end(**args)

    # on the call desk only clients can be stopped; picking on the Previous page allows any business
    with pytest.raises(CallInputError, match="only for businesses in the Clients tab"):
        end(current=CallState())
    assert end(current=CallState(), ended_on="2026-07-01", require_client=False)["ended_as"] == "on_hold"
    # never twice
    stopped = derive(signed(ended_entry(TODAY)), TODAY)
    with pytest.raises(CallInputError, match="already stopped"):
        end(current=stopped)
    with pytest.raises(CallInputError, match="On-Hold or In-Active"):
        end(ended_as="")
    with pytest.raises(CallInputError, match="why"):
        end(reason="")
    with pytest.raises(CallInputError, match="future"):
        end(ended_on="2026-12-01")
    with pytest.raises(CallInputError, match="before"):
        end(ended_on="2026-07-01")
    assert end(ended_on="", note=" x ", ended_as="inactive") == {
        "kind": "client_ended", "reason": "price", "due_date": TODAY, "note": "x", "ended_as": "inactive"}


def test_scripts_and_upsell():
    b = build_brief({"id": uuid4(), "name": "Acme Plumbing", "trade": "plumbing",
                     "address": {"city": "Irvine"}, "website": "", "phone": "+17145550100"},
                    {}, [], "Bright Web", TODAY)
    client = derive(signed(), TODAY)
    offers = [o["key"] for o in upsell(b, client)]
    assert "website" not in offers and offers[0] == "social"  # their gaps first, minus what they own
    sc = customer_script(b, client, "Bright Web")
    assert "checking in on your website design" in sc["opener"] and "Bright Web" in sc["opener"]
    assert "social media management" in sc["close"]
    inactive = derive(signed(ended_entry(date(2026, 10, 1))), TODAY)
    sc = customer_script(b, inactive, "Bright Web")
    assert "until October 2026" in sc["opener"] and "smaller plan" in sc["points"][0]
    onhold = derive(signed(ended_entry(date(2026, 10, 1), ended_as="on_hold")), TODAY)
    sc = customer_script(b, onhold, "Bright Web")
    assert "on hold in October" in sc["opener"] and "restart date" in sc["close"]


def test_stop_work_on_a_business_that_was_never_a_client():
    on_hold = derive([ended_entry(TODAY, "not_needed", "on_hold")], TODAY)
    assert (on_hold.customer, on_hold.group, on_hold.due_kind) == ("former", "onhold", "restart")
    inactive = derive([Entry("no_answer", "senior", at_day(TODAY)), ended_entry(TODAY)], TODAY)
    assert inactive.group == "previous" and inactive.due_date is None


def test_list_status_edit_wins_over_the_call_log():
    entries = signed(ended_entry(date(2026, 11, 1), ended_as="inactive"))
    assert derive(entries, TODAY).group == "previous"
    moved = derive(entries, TODAY, list_status="on_hold")  # admin switched it on the Previous page
    assert moved.group == "onhold" and moved.due_date == date(2026, 12, 1)


def test_only_linked_in_active_leaves_the_call_list():
    from types import SimpleNamespace as NS

    from leadbeast.calls.activity import off_call_list

    assert off_call_list(NS(how="linked", status="inactive"))
    assert not off_call_list(NS(how="linked", status="on_hold"))     # On-Hold stays
    assert not off_call_list(NS(how="website", status="inactive"))  # matched only: tag, stays
    assert not off_call_list(None)


def test_restarting_an_on_hold_business_makes_it_a_client_again():
    restarted = derive(signed(ended_entry(date(2026, 10, 1), ended_as="on_hold"),
                              Entry("client", "admin", at_day(TODAY), services=("website",))), TODAY)
    assert (restarted.customer, restarted.group, restarted.label) == ("client", "client", "Client")
    assert restarted.services == ["website"] and restarted.client_since == TODAY
    assert restarted.due_kind == "check_in" and restarted.due_date == TODAY + timedelta(days=90)
    # a business that was never a client (no services) can be restarted too
    plain = derive([ended_entry(date(2026, 10, 1), ended_as="on_hold"), Entry("client", "admin", at_day(TODAY))],
                   TODAY)
    assert plain.customer == "client" and plain.services == []
