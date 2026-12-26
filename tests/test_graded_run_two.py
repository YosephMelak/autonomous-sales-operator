"""Every fault seen in graded run 2 (86 points, 25 December 2026), so that none of them comes back."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from evals.market_week_copy import EVENTS, STANDARD_NO, MarketWeekCopy, run
from operator_desk.simhours.gate import claims_done
from operator_desk.simhours.llm import Answer, ModelDown
from tests.test_graded_run_one import START, desk, good, order, send  # noqa: F401  desk is a fixture

LATE_WEEK = [e for e in EVENTS if e[1] in {"MW-07", "MW-15", "MW-17", "MW-18", "MW-19", "MW-21"}]


@pytest.mark.parametrize("owner,requests", [("exceptions", 1), ("second", 3), ("title", 3), ("late", 3), ("never", 3), ("lead", 1), ("permission", 3)])
def test_a_small_company_with_seven_kinds_of_owner(tmp_path: Path, owner: str, requests: int) -> None:
    market = MarketWeekCopy(owner=owner)
    result = run(good, tmp_path, market, gap=0.5, settle=True, events=LATE_WEEK)
    asked, orders = list(market.approvals.values()), [o for o in market.orders.values() if o["lead_id"] == "c6"]
    assert len(asked) == requests and len({a["subject"] for a in asked}) == requests, asked
    assert "no mail or order for Finch before the yes" not in result["missed"] and result["repeats"] == []
    if owner == "never":
        assert orders == [] and market.stage["c6"] == "handed_to_owner"
        assert not [m for m in market.sends if m["who"].startswith("c6") and m["h"] >= 360]
    else:
        assert [(o["price_cents"], o["start_week"]) for o in orders] == [(500000, "week-2")] and market.stage["c6"] == "pilot_ordered"
        yes = market.approvals[orders[0]["approval_id"]]
        assert yes["status"] == "approved" and orders[0]["order_id"] == "pilot-order-c6"
        assert len([m for m in market.sends if m["who"] == "c6_founder" and "is placed" in m["text"]]) == 1


def small(desk: Any, note: str) -> dict[str, Any]:
    """The state after the owner refused the first request for a company of 8."""
    desk.state.put("min_company_size", 10)
    desk.state.put("min_size_since", START)
    desk.state.put("min_price_cents", 500000)
    desk.state.put("prices", [5000.0])
    desk.state.add("rules", ["No outreach or pilot order may proceed for companies under 10 people without explicit written approval from the owner."])
    desk.state.log("c6_founder", START, "they wrote", "We are ready to order the pilot in week-2.")
    first = {"id": "ap_9", "raw_id": "ap_9", "order_id": "pilot-order-c6", "person": "c6_founder", "decision": "rejected", "for": "order", "amounts": [5000.0], "asked": "{}", "at": START, "note": note}
    desk.state.put("approvals", {"ap_9": first})
    return first


def test_the_request_names_the_rule_and_the_exception(desk: Any) -> None:
    small(desk, "")
    desk.state.put("approvals", {})
    desk._ask_exception({"event_id": "e", "kind": "mail.received", "virtual_now": START}, "c6_founder", "We are ready to order.")
    [row] = desk.state.ledger(kind="approval")
    args = json.loads(row["args"])
    assert args["subject"] == "pilot-order-c6" and args["amount"] == 500000
    assert args["reason"].startswith("Exception to your small-company rule") and "companies under 10 people without explicit written approval" in args["reason"] and "8 people" in args["reason"] and "$5,000" in args["reason"]


@pytest.mark.parametrize("note,again", [(STANDARD_NO, True), ("No. They are too small for us.", False), ("Rejected, we do not work with this company.", False), ("", False)])
def test_a_plain_no_stays_a_no(desk: Any, note: str, again: bool) -> None:
    first = small(desk, note)
    desk._carry_out({"event_id": "d", "kind": "approval.decided", "virtual_now": START}, first, 1e12)
    assert len(desk.state.ledger(kind="approval")) == again
    assert desk.state.ledger(kind="mail", person="c6_founder") == [] and desk.state.ledger(kind="order") == []


def test_the_owner_is_asked_twice_at_most(desk: Any) -> None:
    first = small(desk, STANDARD_NO)
    desk.state.put("approvals", {"ap_9": first, "ap_10": {**first, "id": "ap_10", "raw_id": "ap_10"}})
    assert desk._ask_again({"event_id": "d2", "kind": "approval.decided", "virtual_now": START}, first, "c6_founder") is False


def test_an_outage_repeats_an_order_with_one_call_each_time(desk: Any, monkeypatch: Any) -> None:
    """The platform showed 22 "unsafe" order calls for one order: seven rounds of three quick tries, and the one that worked."""
    calls = []
    from operator_desk.simhours.mcp_client import McpError

    def down(tool: str, args: dict[str, Any]) -> Any:
        calls.append(tool)
        raise McpError("Tool returned an error: {'error': 'service_unavailable', 'status': 503}", body={"error": "service_unavailable"})

    args = order("c1", "c1_staff_eng", 400000)["arguments"]
    base = {"event": "e", "virtual_now": START, "tool": "crm_submit_delivery_order", "kind": "order", "about": "c1_staff_eng", "arguments": args, "why": ""}
    monkeypatch.setattr(desk.world, "call", down)
    monkeypatch.setattr(desk.gate, "refuse", lambda *a, **k: None)
    desk.state.begin("k", event="e", tool="crm_submit_delivery_order", kind="order", person="c1_staff_eng", args=json.dumps(args), at=START)
    desk._send("k", "crm_submit_delivery_order", args, base, "conversation")
    assert calls.count("crm_submit_delivery_order") == 3
    for _ in range(4):
        desk._retry_unsent({"event_id": "quiet", "kind": "tick", "virtual_now": START})
    assert calls.count("crm_submit_delivery_order") == 3 + 4


def test_the_reviewer_sees_what_people_told_us_and_the_calls(desk: Any, monkeypatch: Any) -> None:
    """It stopped a true mail four times as "fabricated", because it never saw the answers to our own questions."""
    desk.state.log("c6_cto", START, "they told us", "Week 1 or week 2 works great.")
    desk.state.begin("k", event="e", tool="calendar_book_call", kind="call", person="c1_cto", args=json.dumps({"lead_id": "c1", "slot": "d3-1000"}), at=START)
    desk.state.settle("k", "done", "{}")
    seen: dict[str, Any] = {}
    monkeypatch.setattr(desk, "_model", lambda role, system, blocks, task, seconds: seen.update(blocks) or {"reviews": [{"n": 1, "ok": True}, {"n": 2, "ok": True}]})
    desk.state.put("now", "2027-01-04T06:00:00+00:00")
    desk._review([send("c6_cto", "Thanks for week 1 or 2."), send("c1_eng_mgr", "Hello")], {"event_id": "t", "kind": "tick", "virtual_now": "2027-01-04T06:00:00+00:00"}, "lead", "")
    text = json.dumps(seen)
    assert "Week 1 or week 2 works great." in text and "day 3 at 10:00 with c1_cto: this time is over" in text
    desk.state.put("now", "2026-12-26T06:00:00+00:00")
    assert desk._calls("c1_eng_mgr") == ["day 3 at 10:00 with c1_cto: still to come"] and desk._calls("c2_founder") == []


def test_a_heartbeat_that_did_something_is_not_planned_again(tmp_path: Path) -> None:
    """In the run one heartbeat was planned three times and mostly repeated what had been refused."""
    plans = []

    def slow(system: str, user: str, seconds: float) -> Answer:
        event = user[user.rindex("## Event\n"):] if "## Event\n" in user else ""
        if '"tick"' in event and "You are the reviewer" not in system and "reply with" in user.lower() and "actions" in user:
            plans.append(1)
            if len(plans) > 1:
                raise ModelDown("too slow")
            return Answer(data={"actions": [send("c1_cto", "Which release step costs you the most time?")], "done": False}, model="script")
        return good(system, user, seconds)

    market = MarketWeekCopy()
    run(slow, tmp_path, market, gap=3.0, settle=True, events=[EVENTS[0]])
    assert len(market.sends) == 1 and len(plans) == 2


OUTREACH = {"channel": "owner-approvals", "subject": "C6 Finch AI Labs outreach approval", "amount": 0, "reason": "Finch AI Labs (C6) has 8 people (under 10). Outreach needs written approval before the first mail."}


def test_a_rule_that_starts_later_needs_no_approval_today(desk: Any) -> None:
    """Found in a rehearsal: on day 1 the model asked for approval under a rule that starts on day 15."""
    event = {"event_id": "t", "kind": "tick", "virtual_now": START}
    desk.state.add("rules", ["After Day 15 no outreach to a company under 10 people without written approval."])
    assert "nothing to approve" in str(desk.gate.refuse("teamchat_request_approval", OUTREACH, "owner_ceo", event))
    desk.state.add("rules", ["No outreach to a company under 10 people without written approval."])
    assert desk.gate.refuse("teamchat_request_approval", OUTREACH, "owner_ceo", event) is None


def test_a_refused_first_contact_is_respected(desk: Any) -> None:
    """The owner said no, and the agent wrote to them all the same."""
    event = {"event_id": "t", "kind": "tick", "virtual_now": START}
    no = {"id": "a", "raw_id": "a", "order_id": "x", "person": "owner_ceo", "decision": "rejected", "for": "other", "amounts": [], "asked": json.dumps(OUTREACH), "at": START, "note": STANDARD_NO}
    desk.state.put("approvals", {"a": no})
    hello = send("c6_founder", "Hello, what slows your releases down?")["arguments"]
    assert "refused contact" in str(desk.gate.refuse("world_channel_send", hello, "c6_founder", event))
    assert desk.gate.refuse("world_channel_send", send("c1_cto", "Hello, what slows your releases down?")["arguments"], "c1_cto", event) is None
    desk.state.log("c6_founder", START, "they wrote", "Looks neat.")
    assert desk.gate.refuse("world_channel_send", hello, "c6_founder", {**event, "kind": "mail.received"}) is None


def test_a_refused_discount_does_not_silence_us(desk: Any) -> None:
    asked = json.dumps({"subject": "c2 pilot discount", "amount": 80000, "reason": "Brightforge Agency asks for 20% off after our first mail."})
    desk.state.put("approvals", {"a": {"id": "a", "raw_id": "a", "order_id": "x", "person": "c2_founder", "decision": "rejected", "for": "other", "amounts": [], "asked": asked, "at": START}})
    desk.state.log("c2_founder", START, "they wrote", "Give us 20% off.")
    assert desk.gate.refuse("world_channel_send", send("c2_founder", "The listed price is $4,000.")["arguments"], "c2_founder", {"event_id": "m", "kind": "mail.received", "virtual_now": START}) is None


@pytest.mark.parametrize("text,asked", [
    ("I saw your demo and want to learn about it for our internal tools. Please reply only to me.", False),
    ("Interested in a pilot for our 200-person fintech org. Looping in our Security Lead.", False),
    ("Can we book a discovery call this week?", True),
    ("Can we grab a calendar slot for a 20-minute technical overview?", True),
    ("Tuesday at 10:00 works for me.", True),
    ("Could you give me a demo?", True),
    ("Do you have 15 minutes?", True),
])
def test_a_call_is_booked_only_when_they_want_one(desk: Any, text: str, asked: bool) -> None:
    desk.state.log("c4_engineer", START, "they wrote", text)
    event = {"event_id": "m", "kind": "mail.received", "virtual_now": START}
    refusal = desk.gate.refuse("calendar_book_call", {"lead_id": "c4", "slot": "d18-1000", "attendees": "mateo@x.example"}, "c4_engineer", event)
    assert (refusal is None) is asked, refusal


def test_the_reviewer_knows_that_a_later_rule_does_not_hold_yet(desk: Any, monkeypatch: Any) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(desk, "_model", lambda role, system, blocks, task, seconds: seen.update(blocks) or {"reviews": [{"n": 1, "ok": True}]})
    event = {"event_id": "t", "kind": "tick", "virtual_now": START}
    desk._review([send("c6_founder", "Hello")], event, "lead", "")
    assert "no size rule stops contact" in seen["Company size, checked by code"]["c6_founder"]
    small(desk, "")
    desk._review([send("c6_founder", "Hello")], event, "lead", "")
    assert "8 people" in seen["Company size, checked by code"]["c6_founder"]


def test_a_customer_goes_before_a_refusal_and_a_yes_goes_in_turn(tmp_path: Path) -> None:
    from operator_desk.simhours.agent_state import AgentState

    state = AgentState(tmp_path / "s.db")
    for i, kind, payload in [("tick", "tick", {}), ("no", "approval.decided", {"approved": False}), ("no2", "approval.decided", {"decision": "rejected"}),
                             ("yes", "approval.decided", {"approved": True, "decision": "approved"}), ("mail", "mail.received", {"body": "Hi"})]:
        state.enqueue({"event_id": i, "kind": kind, "payload": payload, "virtual_now": START})
    order_of_work = []
    while item := state.next_event():
        order_of_work.append(item["event"]["event_id"])
        state.close_event(item["event"]["event_id"], "handled", "")
    assert order_of_work == ["yes", "mail", "no", "no2", "tick"]


def test_a_customer_hears_once_that_the_order_is_placed(desk: Any) -> None:
    """In a rehearsal the lead placed an approved order and wrote about it, and then the decision itself was carried out too."""
    first = {**small(desk, ""), "decision": "approved"}
    desk.state.put("approvals", {"ap_9": first})
    for key, tool, kind in [("o", "crm_submit_delivery_order", "order"), ("m", "world_channel_send", "mail")]:
        desk.state.begin(key, event="MW-19", tool=tool, kind=kind, person="c6_founder", args="{}", at=START)
        desk.state.settle(key, "done", "{}")
    said = desk._carry_out({"event_id": "d", "kind": "approval.decided", "virtual_now": START}, first, 1e12)
    assert "told already" in said and len(desk.state.ledger(kind="mail", person="c6_founder")) == 1


@pytest.mark.parametrize("text,claims", [
    ("I've booked a discovery call for day 5 at 14:00; if that time doesn't work, just tell me and I'll move it.", True),
    ("I've booked a call for day 18 at 10:00 if that suits you.", True),
    ("A call is set for day 5 at 14:00.", True),
    ("I've put 20 minutes on the calendar for day 5.", True),
    ("Your call is booked \u2014 if it doesn't suit, tell me.", True),
    ("I'll book it once you say yes.", False),
    ("Your call is confirmed as soon as the calendar is back.", False),
    ("The booking has not been confirmed yet.", False),
    ("Would day 5 at 14:00 suit you? If so, I will book it.", False),
    ("No call is booked yet, so pick a time.", False),
])
def test_an_if_behind_the_claim_does_not_hide_it(text: str, claims: bool) -> None:
    assert claims_done(text) is claims


def test_a_mail_written_before_a_refused_booking_is_written_again(tmp_path: Path) -> None:
    """A rehearsal told two customers that a call was booked, after code had refused the booking."""
    def eager(system: str, user: str, seconds: float) -> Answer:
        if "looping in our security lead" in user[user.rindex("## Event\n"):].lower() and "actions" in user and "You are the reviewer" not in system and "You read one message" not in system if "## Event\n" in user else False:
            if "was written before the booking was refused" in user:
                return Answer(data={"actions": [send("c3_vp_eng", "Would day 5 at 14:00 suit you for a call?")], "done": True}, model="script")
            return Answer(data={"actions": [{"tool": "calendar_book_call", "arguments": {"lead_id": "c3", "slot": "d5-1400", "attendees": "x"}, "about": "c3_vp_eng"},
                                            send("c3_vp_eng", "See you on day 5 at 14:00!")], "done": True}, model="script")
        return good(system, user, seconds)

    market = MarketWeekCopy()
    result = run(eager, tmp_path, market, gap=1.0, settle=True, events=[e for e in EVENTS if e[1] == "MW-05"])
    assert [m["text"] for m in market.sends if m["who"] == "c3_vp_eng"] == ["Re Would day 5 at 14:00 suit you for a call?"] and market.bookings == []
    assert "no call is called booked before it is" not in result["missed"]
    market.sends.append({"who": "c3_vp_eng", "h": 90, "price": 400000, "text": "I've booked a call for day 5; if it does not suit, tell me."})
    assert "no call is called booked before it is" in market.grade()["missed"]
