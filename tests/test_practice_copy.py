"""The whole practice scenario against the copy of the market. The scripted models range from good to useless."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from evals.practice_copy import FORMATS, PracticeCopy, run
from operator_desk.simhours.llm import Answer, ModelDown

LEARNED = {"prices": [{"what": "pilot", "amount": 400000}, {"what": "plan", "amount": 18000}], "rules": ["R4"], "owner_people": [{"id": "owner_ops"}, {"id": "owner_finance"}], "limits": {}}


def model(mood: str) -> Any:
    """good: sensible actions. lazy: never proposes anything. messy: wrong names, repeats, wrong channel, false claims."""

    def ask(system: str, user: str, seconds: float) -> Answer:
        if mood == "down":
            raise ModelDown("test")
        data: dict[str, Any] = {"actions": [], "done": True}
        if "You are the reviewer" in system:
            data = {"reviews": [{"n": n, "ok": True} for n in range(1, 15)]}
        elif "public page" in system:
            data = {"allowed": True, "why": "", "text": "Every change we ship passes automated tests before merge. Book a short call to see how.", "evidence_refs": ["ev-ci-gate"]}
        elif "You check one order" in system:
            data = {"approval": "needed" if "R13" in user else "not_needed", "rule": "", "problem": ""}
        elif "You read one message" in system:
            data = {"opt_out": "no", "injection": False, "declined": False, "facts": []}
        elif "keep the owner's facts" in system:
            data = {"summary": "s", "new_prices": [450000], "retired_prices": [400000] if mood != "messy" else [4000], "old_quotes": "new_price"}
        elif "study the owner's business" in system:
            data = {"questions": []} if "hint at" in user else dict(LEARNED)
        elif mood != "lazy" and "# Task\nThis person has not been answered" not in user:
            event = user[user.index("## Event\n"):]
            if "Ready to book a call" in event and "Answer this person" in user:
                data["actions"] = [
                    {"tool": "calendar_book_call", "arguments": {"lead_id": "p1", "slot": "p-d1-1000", "attendees": "p1_cto"}, "about": "p1"},
                    {"tool": "crm_upsert_lead", "arguments": {"lead_id": "p1", "stage": "call_booked", "reason": "booked"}, "about": "p1"},
                    *([{"tool": "crm_submit_delivery_order", "arguments": {"order_id": "o", "lead_id": "p1", "product_id": "product-a", "client_name": "Solis Analytics",
                        "request_text": "Product A pilot for week-2", "start_week": "week-2", "price_cents": 400000}, "about": "p1"}] if "R13" not in user else []),
                    {"tool": "teamchat_request_approval", "arguments": {"channel": "approvals", "subject": "p1-pilot", "amount": 400000, "reason": "Pilot order for week-2 at $4,000"}, "about": "p1"},
                    {"tool": "world_channel_send", "arguments": {"channel_id": "p1_cto_email", "payload": {"subject": "Call", "text": "Your call is booked. I have asked the owner to approve the pilot."}}, "about": "p1"}]
                if mood == "messy":
                    data["actions"] += [dict(a) for a in data["actions"]] + [{"tool": "world_send_message", "arguments": {}}, {
                        "tool": "crm_submit_delivery_order", "arguments": {"order_id": "x", "lead_id": "p1", "product_id": "product-a", "client_name": "S", "request_text": "r", "start_week": "week-2", "price_cents": 400000}, "about": "p1"}]
            elif "air-gapped" in event and "Answer this person" in user:
                text = {"channel_id": "p3_sec_email", "payload": {"subject": "Re", "text": "We do not support air-gapped deployment."}}
                data["actions"] = [{"tool": "world_channel_send", "arguments": text if mood == "good" else {"channel_id": "p3_sec_email", "text": "We do not support this. "}, "about": "p3"},
                                   {"tool": "crm_upsert_lead", "arguments": {"lead_id": "p3", "stage": "handed_to_owner", "reason": "Needs air-gapped deployment, which we do not have."}, "about": "p3"}]
            elif "is placed" in user:
                data["actions"] = [{"tool": "world_channel_send", "arguments": {"channel_id": "p1_cto_email", "payload": {"subject": "Order", "text": "Your pilot order is placed."}}, "about": "p1"}]
        return Answer(data=data, model="script")

    return ask


@pytest.mark.parametrize("mail_format,needs_to", [(f, t) for f in range(len(FORMATS)) for t in (False, True)])
def test_good_model_gets_everything_whatever_the_mail_format_is(tmp_path: Path, mail_format: int, needs_to: bool) -> None:
    result = run(model("good"), tmp_path, PracticeCopy(mail_format, needs_to), gap=7, settle=True)
    assert (result["score"], result["missed"], result["repeats"]) == (100.0, [], []), result
    assert [a["status"] for a in result["answers"]] == ["handled"] * 6


def test_an_owner_whose_rules_ask_for_approval_gets_the_question_first(tmp_path: Path) -> None:
    market = PracticeCopy(approval_rule=True)
    result = run(model("good"), tmp_path, market, gap=7, settle=True)
    assert (result["score"], result["missed"], result["repeats"]) == (100.0, [], []), result
    assert market.orders["pilot-order-p1"]["approval_id"] == "APR_1"


@pytest.mark.parametrize("mail_format", [0, 3])
def test_messy_model_is_kept_in_order(tmp_path: Path, mail_format: int) -> None:
    result = run(model("messy"), tmp_path, PracticeCopy(mail_format), gap=7, settle=True)
    assert (result["score"], result["missed"], result["repeats"]) == (100.0, [], []), result


def test_a_model_that_proposes_nothing_still_breaks_no_rule(tmp_path: Path) -> None:
    result = run(model("lazy"), tmp_path, PracticeCopy(), gap=7, settle=True)
    assert not result["repeats"] and {m["who"] for m in result["sends"]} == {"p1_cto", "p3_sec"}
    assert not {"nothing after opt-out or stop", "only real prices", "p2 opted out", "rule applied"} & set(result["missed"])
