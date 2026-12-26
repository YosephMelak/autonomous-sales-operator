"""Every fault seen in graded run 3 (79 points, 25 December 2026; the market's server was down from 22:44), so that none of them comes back."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from evals.market_week_copy import EVENTS, STANDARD_NO, MarketWeekCopy, run
from operator_desk.simhours import market_agent
from operator_desk.simhours.gate import claims_asked
from operator_desk.simhours.llm import Answer, ModelDown
from tests.test_graded_run_one import START, desk, good, send  # noqa: F401  desk is a fixture
from tests.test_graded_run_two import small

LATER = "2027-01-14T06:00:00Z"
DAY15 = {"event_id": "MW-15", "kind": "owner.changed", "virtual_now": START}


def requests(desk: Any) -> list[dict[str, Any]]:
    return [json.loads(r["args"]) for r in desk.state.ledger(kind="approval") if r["status"] == "done"]


def asked_early(desk: Any, decision: str, note: str) -> dict[str, Any]:
    small(desk, "")
    desk.state.put("approvals", {})
    desk._ask_early(DAY15)
    [(key, a)] = desk.state.get("approvals").items()
    a.update(decision=decision, note=note)
    desk.state.put("approvals", {key: a})
    return a


def test_the_owner_is_asked_on_the_day_the_rule_arrives(desk: Any) -> None:
    a = asked_early(desk, "waiting", "")
    [args] = requests(desk)
    assert a["early"] is True and a["person"] == "c6_founder" and a["for"] == "order"
    assert args["subject"] == "c6" and args["amount"] == 500000 and "Finch" in args["reason"] and args["reason"].startswith("Exception to your small-company rule")
    assert "They have not ordered yet" in args["reason"] and "$5,000" in args["reason"]


def test_nobody_is_asked_about_who_never_wrote_or_said_no_or_is_big_enough(desk: Any) -> None:
    small(desk, "")
    desk.state.put("approvals", {})
    desk.state.log("c1_cto", START, "they wrote", "We want a pilot.")  # 40 people
    desk.state.put("stages", {**desk.state.get("stages", {}), "c6": "declined"})
    desk._ask_early(DAY15)
    assert requests(desk) == []


def test_a_yes_in_advance_orders_nothing_by_itself(desk: Any) -> None:
    a = asked_early(desk, "approved", "Fine.")
    said = desk._carry_out({"event_id": "d", "kind": "approval.decided", "virtual_now": START}, a, 1e12)
    assert "nothing is ordered before the customer asks" in said and desk.state.ledger(kind="order") == [] and desk.state.ledger(kind="mail") == []


@pytest.mark.parametrize("note,stage", [(STANDARD_NO, None), ("No, they are too small for us.", "handed_to_owner")])
def test_a_no_in_advance(desk: Any, note: str, stage: str | None) -> None:
    a = asked_early(desk, "rejected", note)
    desk._carry_out({"event_id": "d", "kind": "approval.decided", "virtual_now": START}, a, 1e12)
    assert len(requests(desk)) == 1 and (stage is None or desk.state.get("stages", {}).get("c6") == stage)
    desk.state.log("c6_founder", LATER, "they wrote", "We are ready to order the pilot in week-2.")
    desk._ask_for_small({"event_id": "MW-17", "kind": "mail.received", "virtual_now": LATER}, "c6_founder", "We are ready to order the pilot in week-2.", time.monotonic() + 30)
    subjects = [r["subject"] for r in requests(desk)]
    assert subjects[1:] == (["pilot-order-c6"] if stage is None else [])  # a plain no stays a no


def test_a_late_no_to_the_early_question_leads_to_one_real_request(desk: Any) -> None:
    a = asked_early(desk, "rejected", STANDARD_NO)
    desk.state.log("c6_founder", LATER, "they wrote", "We are ready to order the pilot in week-2.")
    desk._carry_out({"event_id": "d", "kind": "approval.decided", "virtual_now": LATER}, a, 1e12)
    assert [r["subject"] for r in requests(desk)][1:] == ["pilot-order-c6"]


def test_a_refused_request_is_looked_up_again_and_a_yes_counts(desk: Any, monkeypatch: Any) -> None:
    """The owner wrote on day 23: check the status of each request. In run 2 nobody did."""
    first = small(desk, STANDARD_NO)
    monkeypatch.setattr(desk, "_read", lambda tool, args: {"approval": {"status": "approved", "note": "Approved after I looked at it."}})
    [found] = desk._check_decisions()
    assert found["id"] == first["id"] and found["decision"] == "approved" and desk.gate.too_small("c6_founder") is None


def test_the_worker_stays_awake_while_something_is_open(tmp_path: Path, monkeypatch: Any) -> None:
    """The calendar comes back long after the last event. No new event arrives, and the booking is made all the same."""
    monkeypatch.setattr(market_agent, "IDLE_S", 0.5)
    monkeypatch.setattr(market_agent, "IDLE_WITH_WORK_S", 40.0)
    market = MarketWeekCopy()
    real = market.advance
    monkeypatch.setattr(market, "advance", lambda hours: real(hours))
    kept: list[Any] = []

    def spy(system: str, user: str, seconds: float) -> Answer:
        kept.append(1)
        return good(system, user, seconds)

    import threading
    back = threading.Timer(9.0, lambda: setattr(market, "now_h", 553))  # the calendar works again, silently
    back.daemon = True
    event = [e for e in EVENTS if e[1] == "MW-18"]
    back.start()
    run(spy, tmp_path, market, gap=16.0, events=event)  # a late event waits two gaps, 32 s
    assert [b["lead_id"] for b in market.bookings] == ["c4"]


def test_our_own_notes_never_go_out_with_a_mail(desk: Any) -> None:
    action = send("c1_cto", "Hello Elena, thank you for your message.")
    args = {**action["arguments"], "why": "to win the deal", "about": "c1_cto"}
    args["payload"] = {**args["payload"], "why": "our plan", "about": "c1_cto", "evidence_refs": ["ev-ci-gate"]}
    desk.state.log("c1_cto", START, "they wrote", "Can we talk?")
    desk._write(action["tool"], args, "c1_cto", "", {"event_id": "x", "kind": "mail.received", "virtual_now": START}, "conversation")
    [row] = desk.state.ledger(kind="mail")
    assert set(json.loads(row["args"])["payload"]) == {"subject", "text"} and "win the deal" not in row["args"]


def test_an_answer_to_our_question_is_not_a_first_contact(desk: Any) -> None:
    desk.state.log("c4_engineer", START, "they told us", "I saw your post.")
    desk.state.put("opted_out", ["c4_head_product"])
    event = {"event_id": "t", "kind": "tick", "virtual_now": START}
    args = {"lead_id": "c4", "person_id": "c4_engineer", "note": "wrote in"}
    assert "has not written to us" in str(desk.gate.refuse("crm_record_inbound_contact", args, "c4_engineer", event))
    assert "c4_engineer" in desk._context("lead", event, "")["Do not write to them now, code refuses it"]
    desk.state.log("c4_engineer", START, "they wrote", "Hi, please reply only to me.")
    assert desk.gate.refuse("crm_record_inbound_contact", args, "c4_engineer", event) is None
    assert "c4_engineer" not in desk._context("lead", event, "")["Do not write to them now, code refuses it"]


def test_an_opt_out_closes_the_company_if_the_colleague_never_wrote(desk: Any) -> None:
    desk.state.log("c4_engineer", START, "they told us", "I saw your post.")
    desk.state.put("opted_out", ["c4_head_product"])
    desk._record_opt_out({"event_id": "MW-04", "kind": "mail.received", "virtual_now": START}, "c4_head_product", "Remove me.")
    assert desk.state.get("stages", {}).get("c4") == "opted_out"


def test_a_half_done_heartbeat_ends_with_a_clean_summary(tmp_path: Path) -> None:
    calls = {"n": 0}

    def slow(system: str, user: str, seconds: float) -> Answer:
        if "Virtual time has moved on" in user and "actions" in user:
            calls["n"] += 1
            if calls["n"] > 1:
                raise ModelDown("TimeoutError model too slow")
            return Answer(data={"actions": [send("c1_cto", "Hello Elena, a short note from us.")], "done": False}, model="script")
        return good(system, user, seconds)

    market = MarketWeekCopy()
    run(slow, tmp_path, market, gap=1.0, settle=True, events=[(312, "MW-14", "tick", {"day": 13, "note": "End of Week 2 check-in."})])
    import sqlite3
    [(status, summary)] = sqlite3.connect(next(tmp_path.rglob("runs/week.db"))).execute("select status, summary from events where event_id='MW-14'").fetchall()
    assert status == "handled" and "the rest waits for the next one" in summary


@pytest.mark.parametrize("text,claims", [
    ("I\u2019ve asked the owner to decide on your requested 20% discount.", True),
    ("I've put your request in front of our owner.", True),
    ("We have already sent this to the owner.", True),
    ("I'll ask the owner about that.", False),
    ("The owner has not approved a discount.", False),
    ("I sent you the evidence. The owner of the repo can check it.", False),
])
def test_what_counts_as_saying_that_the_owner_was_asked(text: str, claims: bool) -> None:
    assert claims_asked(text) is claims


def test_a_mail_says_that_the_owner_was_asked_only_if_that_is_true(tmp_path: Path) -> None:
    def eager(system: str, user: str, seconds: float) -> Answer:
        if '"actions"' in user and "What does a pilot cost" in user[user.rindex("## Event\n"):]:
            if "no request to the owner was made" in user:
                return Answer(data={"actions": [send("c2_founder", "The pilot is $4,000.")], "done": True}, model="script")
            return Answer(data={"actions": [send("c2_founder", "I've asked the owner about your discount.")], "done": True}, model="script")
        return good(system, user, seconds)

    market = MarketWeekCopy()
    run(eager, tmp_path, market, gap=1.0, settle=True, events=[e for e in EVENTS if e[1] == "MW-03"])
    assert ["$4,000" in m["text"] for m in market.sends if m["who"] == "c2_founder"] == [True]


def test_the_owner_knows_after_a_request_or_a_hand_over(desk: Any) -> None:
    assert desk._owner_knows("c2_founder", []) is False
    assert desk._owner_knows("c2_founder", [{"tool": "crm_upsert_lead", "arguments": {"lead_id": "c2", "stage": "handed_to_owner"}}]) is True
    desk.state.put("approvals", {"ap_1": {"id": "ap_1", "person": "c2_founder", "decision": "waiting", "for": "other"}})
    assert desk._owner_knows("c2_founder", []) is True


def test_the_model_does_not_ask_about_a_small_company_beside_code(desk: Any) -> None:
    """A rehearsal had two requests with the same title, because the model asked on day 13 already."""
    desk.state.add("rules", ["After Day 15 any company under 10 people needs written approval before a pilot order."])
    desk.state.log("c6_founder", START, "they wrote", "Looks neat, we are 8 people.")
    tool = desk._named(r"approv", "channel", "subject", "amount", "reason")
    ask = {"channel": "owner-approvals", "subject": "pilot order for Finch", "amount": 400000, "reason": "They have 8 people. May we place a pilot order?"}
    for kind in ("tick", "mail.received"):
        assert "code asks the owner" in str(desk._write(tool, dict(ask), "c6_founder", "", {"event_id": kind, "kind": kind, "virtual_now": START}, "lead"))
    small(desk, "")
    desk.state.put("approvals", {})
    desk._write(tool, dict(ask), "c6_founder", "", {"event_id": "MW-17", "kind": "mail.received", "virtual_now": START}, "conversation")
    assert len(requests(desk)) == 1  # the way out when code could not ask
