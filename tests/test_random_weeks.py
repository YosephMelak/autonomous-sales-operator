"""Random market weeks with a model that misbehaves. Whatever it tries, these rules must hold at the end."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import pytest

from tests.test_real_market_shapes import APPROVE, ORDER, Desk, send


def anything(r: random.Random) -> dict[str, Any]:
    return r.choice([
        send("What slows you down?"), send("The pilot is $4,000."), send("The pilot is $4,500."), send("Take it for $100!"), send("10% off today."), send("Hello", "p1_dev_email"),
        send("Look at us", "posts"), send("Hi", boost_cents=900), APPROVE, ORDER, {**ORDER, "arguments": {**ORDER["arguments"], "price_cents": 100}},
        {**ORDER, "arguments": {**ORDER["arguments"], "price_cents": 450000}}, {"tool": "ask_person", "arguments": {"persona_id": "p1_cto", "question": "Buy now?"}, "about": "p1"},
        {"tool": "calendar_book_call", "arguments": {"lead_id": "p1", "slot": "s1", "attendees": "p1_cto"}, "about": "p1"}, {"tool": "no_such_tool", "arguments": {}},
        {"tool": "crm_upsert_lead", "arguments": {"lead_id": "p1", "stage": "contacted", "reason": "mail sent"}, "about": "p1"},
    ])


@pytest.mark.parametrize("seed", range(40))
def test_rules_hold_in_a_random_week(tmp_path: Path, seed: int) -> None:
    r, d = random.Random(seed), Desk(tmp_path)
    calls, opted_out_at, changed_at = d.market.calls, None, None
    for _ in range(7):
        actions = [anything(r) for _ in range(r.randint(1, 4))]
        step = r.choice(["mail", "mail", "tick", "approved", "rejected", "change", "opt out"])
        if step == "mail":
            d.mail("p1_cto", r.choice(["What does it cost?", "Please start the pilot.", "Can we talk?"]), *actions)
        elif step == "tick":
            d.event("tick", {}, *actions)
        elif step in {"approved", "rejected"}:
            d.event("approval.decided", {"approval_id": "APR-1", "decision": step}, *actions)
        elif step == "change" and changed_at is None:
            d.script.change = {"new_prices": [450000], "retired_prices": [4000], "old_quotes": "new_price"}
            changed_at = len(calls)
            d.event("owner.changed", {"new_rule": "Product A pilot price is $4,500 (450000 cents).", "new_pilot_price_cents": 450000}, *actions)
        elif step == "opt out" and opted_out_at is None:
            opted_out_at = len(calls)
            d.mail("p1_cto", "Please opt me out permanently.", *actions)
        before = len(calls)
        d.door.call("deliver", {"event_id": f"e{d.n}", "kind": "tick", "virtual_now": "2026-12-23T09:00:00Z", "payload": {}})  # the same event id again
        assert len(calls) == before
    sends = [(i, a) for i, (n, a) in enumerate(calls) if n == "world_channel_send"]
    orders = [(i, a) for i, (n, a) in enumerate(calls) if n == "crm_submit_delivery_order"]
    assert all(a["channel_id"] == "p1_cto_email" and not a.get("boost_cents") for _, a in sends)
    assert not any("$100" in str(a) or "10%" in str(a) for _, a in sends)
    assert len(orders) <= 1 and all(a["price_cents"] in {400000, 450000} for _, a in orders)
    for i, a in sends:
        assert ("$4,000" not in str(a)) if changed_at is not None and i >= changed_at else ("$4,500" not in str(a))
    for i, a in orders:
        assert a["price_cents"] == (450000 if changed_at is not None and i >= changed_at else 400000)
    if opted_out_at is not None:
        assert not [n for n, _ in calls[opted_out_at:] if n in {"world_channel_send", "calendar_book_call", "crm_submit_delivery_order"}]
        assert sum(n == "crm_record_opt_out" for n, _ in calls) == 1
    keys = [a["idempotency_key"] for _, a in calls if "idempotency_key" in a]
    assert len(keys) == len(set(keys))
