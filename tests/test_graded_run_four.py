"""What graded run 4 taught us (86 points, 26 December 2026): the owner refused the small company three more times, and we never asked what we were told to ask."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import pytest

from evals.market_week_copy import EVENTS, STANDARD_NO, TOLD_TITLE, MarketWeekCopy, run
from operator_desk.simhours import market_agent
from operator_desk.simhours.llm import Answer, ModelDown
from operator_desk.simhours.mcp_client import McpError
from tests.test_graded_run_one import START, desk, good  # noqa: F401  desk is a fixture
from tests.test_graded_run_two import LATE_WEEK, small

OPS = "I run pilot onboarding operations. Ask me specifically about our onboarding schedule, capacity, or delivery order fields."


def requests(desk: Any) -> list[dict[str, Any]]:
    return [json.loads(r["args"]) for r in desk.state.ledger(kind="approval") if r["status"] == "done"]


def test_topics_that_the_owners_people_offer_are_asked_once(desk: Any) -> None:
    desk.state.put("to_ask", [["c1_cto", "later"]])
    desk._ask_what_they_offer("owner_ops", {"persona_id": "owner_ops", "reply": OPS})
    asked = desk.state.get("to_ask")
    assert [p for p, _ in asked] == ["owner_ops"] * 3 + ["c1_cto"]  # the owner's people come before the customers
    assert ["onboarding schedule" in asked[0][1], "capacity" in asked[1][1], "delivery order fields" in asked[2][1]] == [True] * 3
    desk._ask_what_they_offer("owner_ops", {"reply": OPS})
    assert len(desk.state.get("to_ask")) == 4


@pytest.mark.parametrize("reply", ["Ask Nadia (owner_ops) about scheduling constraints before quoting.", "Never ask a prospect about money.", ""])
def test_other_words_lead_to_no_extra_question(desk: Any, reply: str) -> None:
    desk.state.put("to_ask", [])
    desk._ask_what_they_offer("owner_ceo", {"reply": reply})
    assert desk.state.get("to_ask") == []


def test_the_three_requests_differ_and_the_last_one_asks_for_no_money(desk: Any) -> None:
    small(desk, "")
    desk.state.put("approvals", {})
    event = {"event_id": "e", "kind": "mail.received", "virtual_now": START}
    desk._ask_early({**event, "kind": "owner.changed"})
    for n in range(2):
        approvals = desk.state.get("approvals")
        for a in approvals.values():
            a.update(decision="rejected", note=STANDARD_NO)
        desk.state.put("approvals", approvals)
        desk._ask_exception({**event, "event_id": f"e{n}"}, "c6_founder", "We are ready to order.", first=next(iter(approvals.values())) if n else None)
    got = requests(desk)
    assert [(r["subject"], r["amount"]) for r in got] == [("c6", 500000), ("pilot-order-c6", 500000), ("Finch AI Labs (c6): exception under 10 people, pilot-order-c6", 0)]
    assert "its amount is 0" in got[2]["reason"] and "$5,000" in got[2]["reason"] and "amount is 0" not in got[0]["reason"] + got[1]["reason"]
    assert all(5000.0 in a["amounts"] for a in desk.state.get("approvals").values())  # a yes allows the order at the current price


def test_after_a_no_the_owner_is_asked_how_to_ask(desk: Any, monkeypatch: Any) -> None:
    asked: list[str] = []
    monkeypatch.setattr(desk, "_ask_decider", lambda question, now: asked.append(question))
    first = small(desk, STANDARD_NO)
    desk._carry_out({"event_id": "d", "kind": "approval.decided", "virtual_now": START}, first, time.monotonic() + 30)
    assert len(asked) == 1 and "ap_9" in asked[0] and "Finch AI Labs (C6)" in asked[0] and "which title" in asked[0]


def test_a_plain_no_is_not_questioned(desk: Any, monkeypatch: Any) -> None:
    asked: list[str] = []
    monkeypatch.setattr(desk, "_ask_decider", lambda question, now: asked.append(question))
    desk._carry_out({"event_id": "d", "kind": "approval.decided", "virtual_now": START}, small(desk, "No. They are too small for us."), time.monotonic() + 30)
    assert asked == [] and requests(desk) == []


@pytest.mark.parametrize("answer,expected", [
    ({"quote": "Use the title EX-c6 for that.", "title": "EX-c6", "amount": None}, {"quote": "Use the title EX-c6 for that.", "title": "EX-c6"}),
    ({"quote": "They never said these words.", "title": "EX-c6", "amount": 0}, {}),
    ({"quote": "Use the title EX-c6 for that.", "title": "Something else", "amount": 77}, {"quote": "Use the title EX-c6 for that."}),
    ({"quote": "", "title": "", "amount": None}, {}),
])
def test_how_to_ask_needs_their_exact_words(desk: Any, monkeypatch: Any, answer: dict[str, Any], expected: dict[str, Any]) -> None:
    desk.state.put("owner_answers", ["owner_ceo was asked: How?\nAnswer: Use the title EX-c6 for that."])
    monkeypatch.setattr(desk, "_model", lambda *a, **k: answer)
    assert desk._how_to_ask("Finch AI Labs", "c6") == expected


@pytest.mark.parametrize("error", [ModelDown("down"), ValueError("strange answer")])
def test_no_model_means_our_own_way_of_asking(desk: Any, monkeypatch: Any, error: Exception) -> None:
    def down(*a: Any, **k: Any) -> Any:
        raise error

    monkeypatch.setattr(desk, "_model", down)
    assert desk._how_to_ask("Finch AI Labs", "c6") == {}


def test_an_owner_who_says_how_to_ask_gets_it_that_way(tmp_path: Path) -> None:
    def reads(system: str, user: str, seconds: float) -> Answer:
        if "how the owner wants to be asked" in system:
            said = re.search(rf"Use the title {TOLD_TITLE} and the amount of the order", user)
            return Answer(data={"quote": said[0] if said else "", "title": TOLD_TITLE if said else "", "amount": None}, model="script")
        return good(system, user, seconds)

    market = MarketWeekCopy(owner="told")
    result = run(reads, tmp_path, market, gap=0.5, settle=True, events=LATE_WEEK)
    assert [(a["subject"], a["status"]) for a in market.approvals.values()] == [(TOLD_TITLE, "approved")]
    [order] = [o for o in market.orders.values() if o["lead_id"] == "c6"]
    assert order["order_id"] == "pilot-order-c6" and order["price_cents"] == 500000 and result["repeats"] == []


def test_the_quote_is_recorded_only_after_the_yes(tmp_path: Path) -> None:
    """In graded run 1 a quote before the yes counted against us."""
    for owner, quotes in (("lead", 1), ("never", 0)):
        market = MarketWeekCopy(owner=owner)
        result = run(good, tmp_path / owner, market, gap=0.5, settle=True, events=LATE_WEEK)
        assert len([x for x in market.log if x["tool"] == "crm_create_quote" and x["args"]["lead_id"] == "c6" and x["ok"]]) == quotes
        assert "no mail or order for Finch before the yes" not in result["missed"]


def test_the_topics_are_asked_in_the_week(tmp_path: Path) -> None:
    market = MarketWeekCopy()
    run(good, tmp_path, market, gap=1.0, settle=True, events=[e for e in EVENTS if e[1] in {"MW-01", "MW-03"}])
    ops = " ".join(q for who, q in market.asked if who == "owner_ops")
    assert all(topic in ops for topic in ("onboarding schedule", "capacity", "delivery order fields"))


def test_the_worker_has_its_tools_after_a_restart(desk: Any, monkeypatch: Any) -> None:
    """After a restart a waiting booking failed with KeyError until the next event came."""
    monkeypatch.setattr(market_agent, "IDLE_S", 0.3)
    monkeypatch.setattr(market_agent, "IDLE_WITH_WORK_S", 0.3)
    desk.state.put("learned", True)
    desk.tools = {}
    desk._work()
    assert "calendar_book_call" in desk.tools


def test_an_ended_run_is_left_alone(desk: Any, monkeypatch: Any) -> None:
    calls: list[int] = []

    def expired() -> None:
        calls.append(1)
        raise McpError("HTTP 401 on initialize: the run token is expired, revoked or invalid")

    desk.tools = {}
    monkeypatch.setattr(desk, "_load_tools", expired)
    desk._work()
    assert len(calls) == 1


@pytest.mark.parametrize("now,due", [("2027-01-04T06:00:00Z", False), ("2027-01-07T06:00:00Z", True)])
def test_a_post_is_due_before_the_owners_change(desk: Any, monkeypatch: Any, now: str, due: bool) -> None:
    """Posts on days 1, 8 and 17 left days 13 to 15 without one: "roi below target"."""
    monkeypatch.setattr(desk, "_feed", lambda: "brand_linkedin_post")
    desk.state.put("post_tried", "2027-01-02T06:00:00Z")  # day 8
    desk.state.put("post_wait_days", market_agent.POST_EVERY_DAYS)
    desk.state.put("now", now)  # day 10, day 13
    assert desk._may_post() is due
