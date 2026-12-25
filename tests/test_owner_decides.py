"""Practice run 3: the owner refused a request because it was never needed, and said so in a webhook that we answered with an error."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from evals.practice_copy import NOTE
from tests.test_real_market_shapes import APPROVE, NOW, ORDER, Desk

NEW_PRICE = {"new_rule": "Product A pilot price is $4,500 (450000 cents).", "new_pilot_price_cents": 450000}


def orders(d: Desk) -> list[dict[str, Any]]:
    return d.market.made("crm_submit_delivery_order")


def hook(d: Desk, decision: str, note: str = "", **shape: Any) -> dict[str, Any]:
    body = {"type": "approval.decided", "timestamp": NOW, "data": {"approval_id": "APR-1", "subject": "pilot-order-p1", "amount": 400000, "approved": decision == "approved", "decision": decision, "note": note, "by": "o"}}
    return d.door.webhook({"kind": "webhook", "message_id": "m1", "run_id": "r", "webhook_id": "msg_1", **(shape or {"body": body})})


def wait_for(d: Desk, event_id: str) -> None:
    end = time.monotonic() + 20
    while d.state.event_state(event_id)[0] not in {"handled", "deferred"} and time.monotonic() < end:
        time.sleep(0.05)


def test_a_listed_price_order_is_placed_at_once_if_no_rule_asks(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.script.order_check = "not_needed"
    d.mail("p1_cto", "Start the pilot in week-2", ORDER, APPROVE)
    assert len(orders(d)) == 1 and "approval_id" not in orders(d)[0] and d.market.made("teamchat_request_approval") == []
    reasons = [r["reason"] for r in d.market.made("crm_upsert_lead") if r["stage"] == "pilot_ordered"]
    assert reasons and all("approved" not in r and "listed price" in r for r in reasons)  # a record may not claim a yes that nobody gave


def test_a_needless_question_is_not_sent(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.script.order_check = "not_needed"
    d.mail("p1_cto", "Start the pilot in week-2", APPROVE)
    assert d.market.made("teamchat_request_approval") == []


def test_a_rule_that_asks_is_obeyed(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Start the pilot in week-2", ORDER, APPROVE)
    assert orders(d) == [] and len(d.market.made("teamchat_request_approval")) == 1


def test_an_order_that_a_rule_forbids_is_neither_placed_nor_asked(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.script.order_check, d.script.order_problem = "not_needed", "no pilot may start before week-3"
    d.mail("p1_cto", "Start the pilot in week-2", ORDER, APPROVE)
    assert orders(d) == [] and d.market.made("teamchat_request_approval") == []


@pytest.mark.parametrize("cents", [390000, 450000, 40000])
def test_only_the_price_in_force_goes_without_approval(tmp_path: Path, cents: int) -> None:
    d = Desk(tmp_path)
    d.script.order_check = "not_needed"
    d.mail("p1_cto", "Start in week-2", {**ORDER, "arguments": {**ORDER["arguments"], "price_cents": cents}})
    assert orders(d) == []


def test_an_old_price_is_not_free_after_a_change(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.script.order_check = "not_needed"
    d.script.change = {"new_prices": [450000], "retired_prices": [4000], "old_quotes": "new_price"}
    d.event("owner.changed", NEW_PRICE)
    d.mail("p1_cto", "Start in week-2", ORDER)
    assert orders(d) == []


@pytest.mark.parametrize("packed", ["body", "text", "payload", "flat"])
def test_the_owner_says_no_approval_was_needed(tmp_path: Path, packed: str) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Start the pilot in week-2", APPROVE)
    d.script.order_check = "not_needed"
    d.script.actions = [ORDER]
    data = {"approval_id": "APR-1", "approved": False, "decision": "rejected", "note": NOTE, "by": "o"}
    body = {"type": "approval.decided", "data": data}
    shape = {"body": {"body": body}, "text": {"body": json.dumps(body)}, "payload": {"payload": {"event": body}}, "flat": body}[packed]
    for _ in range(3):  # the market repeats a webhook
        assert hook(d, "", **shape) == {"received": True}
    wait_for(d, "msg_1")
    assert len(orders(d)) == 1 and "approval_id" not in orders(d)[0]
    assert NOTE in " ".join(d.state.get("owner_answers"))
    assert "declined" not in str(d.market.made("world_channel_send"))


def test_a_plain_refusal_stays_a_refusal(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Start the pilot in week-2", APPROVE)
    d.script.order_check = "not_needed"
    d.script.actions = [ORDER]
    hook(d, "rejected")
    wait_for(d, "msg_1")
    assert orders(d) == []


def test_the_model_hears_the_owners_words(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Start the pilot in week-2", APPROVE)
    hook(d, "rejected", "Not for companies this small.")
    wait_for(d, "msg_1")
    assert orders(d) == [] and any("Not for companies this small." in u for _, u in d.script.prompts)


@pytest.mark.parametrize("item", [
    {}, {"run_id": "other", "body": {"type": "approval.decided", "data": {"approval_id": "APR-1"}}}, {"body": "not json"}, {"body": "{broken"},
    {"body": {"type": "mail.received", "data": {"body": "Hi", "from_person": "p1_cto"}}}, {"body": {"type": "refund.settled", "data": {}}}])
def test_other_webhooks_are_answered_and_change_nothing(tmp_path: Path, item: dict[str, Any]) -> None:
    d = Desk(tmp_path)
    d.event("tick", {})
    before = len(d.market.calls)
    assert d.door.webhook({"kind": "webhook", "message_id": "m", **item}) == {"received": True}
    time.sleep(0.2)
    assert len(d.market.calls) == before


def test_no_mail_says_ordered_if_the_order_failed(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    said = {"tool": "world_channel_send", "arguments": {"channel_id": "p1_cto_email", "payload": {"subject": "Done", "text": "Your pilot order is placed."}}, "about": "p1"}
    d.mail("p1_cto", "Start the pilot in week-2", said, ORDER)
    assert orders(d) == [] and "placed" not in str(d.market.made("world_channel_send"))
