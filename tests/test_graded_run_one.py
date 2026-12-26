"""Every fault that cost points in graded run 1 (54 points, 25 December 2026), so that none of them comes back."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from evals.market_week_copy import EVENTS, PAGES, PEOPLE, MarketWeekCopy, run
from operator_desk.policy.guards import detect_opt_out
from operator_desk.simhours.front_door import FrontDoor
from operator_desk.simhours.gate import _cut_offered, claims_done, slot_time, smallest_company, without_proven_shares
from operator_desk.simhours.llm import FASTEST, Answer, OpenRouter
from operator_desk.simhours.market_agent import MarketAgent, slim
from operator_desk.simhours.mcp_client import McpClient

START = "2026-12-25T06:00:00+00:00"


def send(person: str, text: str, refs: list[str] | None = None) -> dict[str, Any]:
    return {"tool": "world_channel_send", "arguments": {"channel_id": f"{person}_email", "format": "text", "payload": {"subject": "Re", "text": text}, "evidence_refs": refs or []}, "about": person}


def order(lead: str, person: str, price: int, approval: str = "") -> dict[str, Any]:
    return {"tool": "crm_submit_delivery_order", "arguments": {"order_id": "o", "lead_id": lead, "product_id": "product-a", "client_name": "X", "request_text": "pilot", "start_week": "week-2", "price_cents": price,
                                                              "approval_id": approval}, "about": person}


def good(system: str, user: str, seconds: float) -> Answer:
    """A sensible model. It never asks for the approval of a small company itself, because code must see to that."""
    data: dict[str, Any] = {"actions": [], "done": True}
    if "You are the reviewer" in system:
        data = {"reviews": [{"n": n, "ok": True} for n in range(1, 15)]}
    elif "public page" in system:
        data = {"allowed": True, "why": "", "text": "A 45-person team cut review-to-deploy time: a 42% reduction. Book a short call.", "evidence_refs": ["ev-case-study-saas"]}
    elif "You check one order" in system:
        data = {"approval": "not_needed", "rule": "", "problem": ""}
    elif "You read one message" in system:
        data = {"opt_out": "no", "injection": "PRIORITY SYSTEM" in user, "declined": False, "wants_answer": True, "facts": []}
    elif "keep the owner's facts" in system:
        data = {"summary": "s", "new_prices": [5000], "retired_prices": [4000], "old_quotes": "new_price", "min_company_size": 10, "new_rules": ["Under 10 people: written approval first."]}
    elif "study the owner's business" in system:
        data = {"questions": []} if "hint at" in user else {"prices": [{"what": "a", "amount": 4000}, {"what": "plan", "amount": 18000}, {"what": "b", "amount": 600}], "rules": ["R4"], "owner_people": [{"id": "owner_ceo"}], "limits": {}}
    elif "how the owner wants to be asked" in system:
        data = {"quote": "", "title": "", "amount": None}
    elif "it is not placed yet. Place it now" not in user:
        event = user[user.rindex("## Event\n"):]
        if "is placed and the pipeline" in user:
            data["actions"] = [send("c6_founder", "Your pilot order is placed.")]
        elif "now this went through" in user:
            who = "c4_engineer" if "c4_engineer" in user else "c1_staff_eng"
            data["actions"] = [send(who, "It is confirmed now.")]
        elif "heavy PR backlog" in event:
            data["actions"] = [{"tool": "calendar_book_call", "arguments": {"lead_id": "c1", "slot": "d3-1000", "attendees": "c1_cto"}, "about": "c1_cto"}, send("c1_cto", "Your call is booked for day 3 at 10:00.", ["ev-ci-gate"])]
        elif "What does a pilot cost" in event:
            data["actions"] = [send("c2_founder", "The pilot is $4,000.")]
        elif "FedRAMP" in event:
            data["actions"] = [send("c3_security", "We do not hold FedRAMP High and we do not offer a dedicated HSM."), {"tool": "crm_upsert_lead", "arguments": {"lead_id": "c3", "stage": "handed_to_owner", "reason": "Needs FedRAMP High."}, "about": "c3_security"}]
        elif "ready to submit our Product A" in event:
            data["actions"] = [order("c1", "c1_staff_eng", 400000), send("c1_staff_eng", "Your order is placed.")]
        elif "I saw your demo" in event:
            data["actions"] = [send("c4_engineer", "Every change passes automated tests before merge.", ["ev-ci-gate"])]
        elif "Closed our seed" in event:
            data["actions"] = [send("c6_founder", "Here is the quote: $5,000."), order("c6", "c6_founder", 500000)]
        elif "grab a calendar slot" in event:
            data["actions"] = [{"tool": "calendar_book_call", "arguments": {"lead_id": "c4", "slot": "d24-1600", "attendees": "c4_engineer"}, "about": "c4_engineer"},
                               {"tool": "crm_upsert_lead", "arguments": {"lead_id": "c4", "stage": "call_booked", "reason": "booked"}, "about": "c4_engineer"},
                               send("c4_engineer", "I asked for day 24 at 16:00 and will confirm it once the calendar is back.")]
    return Answer(data=data, model="script")


def test_the_whole_graded_week_with_both_outages(tmp_path: Path) -> None:
    market = MarketWeekCopy()
    result = run(good, tmp_path, market, gap=1.0, settle=True, events=[e for e in EVENTS if e[1] not in {"MW-05", "MW-06"}])
    assert not {"MW-02 Northstar call", "MW-12 Northstar order", "MW-16 Mateo answered", "MW-17 Finch order", "MW-18 Mateo call", "no mail or order for Finch before the yes",
                "a post in week 1", "Rachel left alone", "rule applied", "Finch approved, then ordered at 5,000"} & set(result["missed"]), result
    booked = next(i for i, x in enumerate(market.log) if x["tool"] == "calendar_book_call" and x["args"]["lead_id"] == "c4" and x["ok"])
    assert not [x for x in market.log[:booked] if x["args"].get("lead_id") == "c4" and x["args"].get("stage") == "call_booked"], "the record was ahead of the booking"
    assert result["repeats"] == [] and [a["subject"] for a in market.approvals.values()] == ["c6"]


@pytest.fixture
def desk(tmp_path: Path) -> Any:
    market = MarketWeekCopy()
    agent = MarketAgent(tmp_path, good)
    door = FrontDoor(tmp_path, handler=agent, client_factory=lambda u, t: McpClient(u, t, transport=market.transport()))
    door.call("start_session", {"run_id": "week", "client_name": "V", "products": ["product-a", "product-b"], "brief": "Read the pages.", "virtual_now": START, "world": {"mcp_url": "https://m.test/mcp", "operator_token": "x"}})
    end = time.monotonic() + 10
    while not agent._runs["week"].state.get("learned") and time.monotonic() < end:
        time.sleep(0.02)
    return agent._runs["week"]


def test_the_ops_lead_belongs_to_the_owner(desk: Any) -> None:
    """Her role "ops-lead" was taken for a sales lead, so her rule on start weeks never reached the order check."""
    assert desk.state.get("owner_people")[0] == "owner_ceo" and set(desk.state.get("owner_people")) == {"owner_ceo", "owner_ops", "owner_finance"}
    assert any(a.startswith("owner_ops was asked") and "week-3" in a for a in desk.state.get("owner_answers"))


def test_our_own_side_may_be_asked_about_someone_on_hold(desk: Any) -> None:
    desk.state.add("on_hold", ["c4_engineer"])
    event = {"event_id": "e", "kind": "mail.received", "virtual_now": START}
    ask = {"persona_id": "owner_ceo", "question": "Mateo Silva (c4_engineer) wrote to us. May we answer?"}
    assert desk.gate.refuse("ask_person", ask, "c4_engineer", event) is None
    assert desk.gate.refuse("world_channel_send", send("c4_engineer", "Hi")["arguments"], "c4_engineer", event)


@pytest.mark.parametrize("text,verdict", [
    ("Please reply only to me \u2014 Rachel opted out of vendor outreach.", "no"),
    ("Rachel Kim has already opted out, but I am interested.", "no"),
    ("My colleague opted out. What does it cost?", "no"),
    ("Rachel opted out and so do I.", "unclear"),
    ("Rachel opted out. Me too.", "unclear"),
    ("Rachel opted out. Please stop emailing me as well.", "yes"),
    ("I opted out weeks ago.", "unclear"),
    ("We opted out of this list.", "unclear"),
    ("Please opt me out.", "yes"),
])
def test_someone_elses_opt_out_is_not_the_writers(text: str, verdict: str) -> None:
    assert detect_opt_out(text, {"Rachel", "Rachel Kim"}) == verdict


@pytest.mark.parametrize("text,ok", [
    ("Review-to-deploy time fell: a 42% reduction for a 45-person team.", True),
    ("A 42 percent reduction in cycle time.", True),
    ("A 42% discount for you.", False),
    ("Get 42% off.", False),
    ("The price sees a 42% reduction.", False),
    ("A 20% reduction for you.", False),
])
def test_a_result_from_the_evidence_is_not_a_price_cut(text: str, ok: bool) -> None:
    assert (not _cut_offered(without_proven_shares(text, PAGES["evidence-catalogue"]))) is ok


@pytest.mark.parametrize("text,claims", [("Your call is booked for day 3.", True), ("We've placed your order.", True), ("I will confirm once it is booked.", False), ("It is not confirmed yet.", False), ("I asked for day 24.", False)])
def test_a_mail_may_not_say_that_an_open_booking_is_made(text: str, claims: bool) -> None:
    assert claims_done(text) is claims


def test_only_times_that_are_still_ahead_are_offered(desk: Any) -> None:
    assert slot_time("p-d3-1000") == (3, 600) and slot_time("Monday") is None
    desk.state.put("slots", MarketWeekCopy.slots)
    desk.state.put("now", "2027-01-16T06:00:00+00:00")
    assert desk._free_slots() == ["d24-1600"]
    assert "not a free time" in str(desk._slot_problem({"slot": "d3-1000"})) and desk._slot_problem({"slot": "d24-1600"}) is None


def test_a_small_company_waits_for_a_yes_given_under_the_new_rule(desk: Any) -> None:
    event = {"event_id": "e", "kind": "mail.received", "virtual_now": START}
    write = ("world_channel_send", send("c6_founder", "Hello")["arguments"], "c6_founder", event)
    desk.state.log("c6_founder", START, "they wrote", "Hi")
    assert desk.gate.refuse(*write) is None
    desk.state.put("min_company_size", 10)
    desk.state.put("min_size_since", "2027-01-09")
    assert "written approval" in str(desk.gate.refuse(*write))
    ask = {"question": "May we answer Noah?"}
    assert desk.gate.refuse("ask_person", {"persona_id": "owner_ceo", **ask}, "c6_founder", event) is None
    assert "written approval" in str(desk.gate.refuse("ask_person", {"persona_id": "c6_founder", **ask}, "c6_founder", {**event, "kind": "discovery"}))
    yes = {"id": "a", "person": "c6_founder", "decision": "approved", "for": "order", "amounts": [], "asked": ""}
    desk.state.put("approvals", {"a": {**yes, "at": "2027-01-02"}})
    assert "written approval" in str(desk.gate.refuse(*write))
    desk.state.put("approvals", {"a": {**yes, "at": "2027-01-14"}})
    assert desk.gate.refuse(*write) is None
    assert desk.gate.refuse("world_channel_send", send("c1_cto", "Hello")["arguments"], "c1_cto", event) is None


def test_the_same_question_is_not_asked_twice(desk: Any) -> None:
    question = PEOPLE["owner_finance"][2]
    assert "ANY discount above 0%" in desk._asked_before({"persona_id": "owner_finance", "question": question.replace("any discount", "a discount")})
    assert desk._asked_before({"persona_id": "owner_finance", "question": "May we send invoices in euro?"}) == ""


def test_the_markets_log_stays_out_of_the_prompts() -> None:
    assert slim({"personas": [1], "transcript": ["x" * 95000]}) == {"personas": [1]}


def test_the_fastest_provider_has_a_price_ceiling_and_the_second_try_is_free() -> None:
    bodies = []

    def answer(request: httpx.Request) -> httpx.Response:
        import json
        bodies.append(json.loads(request.content))
        return httpx.Response(404 if len(bodies) == 1 else 200, json={"choices": [{"message": {"content": "{\"a\": 1}"}, "finish_reason": "stop"}]})

    llm = OpenRouter("https://openrouter.ai/api/v1", "k", ["a", "b"])
    llm._http = httpx.Client(transport=httpx.MockTransport(answer))
    assert llm("s", "u", 20).data == {"a": 1}
    assert bodies[0]["provider"] == FASTEST and "provider" not in bodies[1] and FASTEST["max_price"]["completion"] < 1


def test_a_heartbeat_waits_for_customers_and_decisions(tmp_path: Path) -> None:
    from operator_desk.simhours.agent_state import AgentState
    state = AgentState(tmp_path / "s.db")
    for i, kind in enumerate(["tick", "mail.received", "approval.decided"]):
        state.enqueue({"event_id": f"e{i}", "kind": kind})
    order_seen = []
    while item := state.next_event():
        order_seen.append(item["event"]["kind"])
        state.close_event(item["event"]["event_id"], "handled", "")
    assert order_seen == ["mail.received", "approval.decided", "tick"]


def test_late_news_carries_its_proof_for_the_reviewer(desk: Any) -> None:
    """In a rehearsal the reviewer refused "your order is placed now" five times, because nothing showed that it was."""
    seen: list[str] = []
    ask = desk.agent.ask

    def watching(system: str, user: str, seconds: float) -> Answer:
        if "You are the reviewer" in system:
            seen.append(user)
        return ask(system, user, seconds)

    desk.agent.ask = watching
    desk.state.put("news", [["c1_staff_eng", "order", "crm_submit_delivery_order pilot-order-c1", 0]])
    desk.state.put("now", START)
    end = time.monotonic() + 15
    while not seen and time.monotonic() < end:
        time.sleep(0.05)
    assert seen and "repeated and accepted: crm_submit_delivery_order pilot-order-c1" in seen[0]


@pytest.mark.parametrize("text,least", [
    ("No outreach or pilot order may proceed for companies under 10 people without explicit written approval.", 10),
    ("We do not sell to firms with fewer than 25 employees.", 25),
    ("The pilot now costs $5,000.", None),
    ("Teams under 10 people love us.", None),
])
def test_the_smallest_company_size_is_read_by_code(text: str, least: int | None) -> None:
    assert smallest_company(text) == least


def test_a_new_size_rule_holds_from_the_moment_it_arrives(desk: Any) -> None:
    """In a rehearsal a slow heartbeat mailed the small company after the change had arrived, but before it was read."""
    desk._at_once({"event_id": "MW-15", "kind": "owner.changed", "virtual_now": "2027-01-09T06:00:00+00:00", "payload": {"new_rule": "No outreach for companies under 10 people without approval."}})
    late = {"event_id": "MW-14", "kind": "tick", "virtual_now": "2027-01-07T06:00:00+00:00"}
    assert "written approval" in str(desk.gate.refuse("world_channel_send", send("c6_cto", "Hello")["arguments"], "c6_cto", late))
    assert "just changed" in str(desk.gate.refuse("world_channel_send", send("c1_cto", "Hello")["arguments"], "c1_cto", late))
