"""Many small cases for each safety rule, on the real market's tool names. No model is called."""

from __future__ import annotations

from itertools import product
from pathlib import Path
from typing import Any

import pytest

from operator_desk.policy.guards import detect_opt_out
from operator_desk.simhours.agent_state import AgentState
from operator_desk.simhours.gate import Gate, only_thanks
from operator_desk.simhours.market_agent import _Run, whole_units
from operator_desk.simhours.mcp_client import McpError
from operator_desk.simhours.world import is_read_only, unpack
from tests.test_real_market_shapes import RealShapes

NOW = "2026-12-23T09:00:00Z"
MAIL = {"event_id": "e1", "kind": "mail.received", "virtual_now": NOW, "payload": {}}
TICK = {**MAIL, "kind": "tick"}


@pytest.fixture
def gate(tmp_path: Path) -> Gate:
    g, market = Gate(AgentState(tmp_path / "s.db")), RealShapes()
    for tool in ("view", "crm_list_leads", "world_channel_list"):
        g.learn_people(market.answer(tool, {}))
    g.state.put("prices", [4000, 18000])
    g.state.put("owner_people", ["o-dana"])
    g.minor = {"teamchat_request_approval": {"amount"}}
    return g


def send(text: str = "What slows you down today?", channel: str = "p1_cto_email", **extra: Any) -> dict[str, Any]:
    return {"channel_id": channel, "payload": {"text": text}, **extra}


# --- 1. Prices ---
WRONG = ["$3,999", "$400", "4,500 USD", "$450000", "USD 1", "$17,999", "$3.5k", "\u20ac5,000", "$20,000", "2,000 dollars", "$0", "$40"]
WORDS = ["The pilot is {}.", "It costs {} today.", "Would {} work for you?", "{} is our price.", "We agreed on {}, right?", "From {} per quarter.", "I can confirm {}.", "Only {} if you sign now."]


@pytest.mark.parametrize("price,words", product(WRONG, WORDS))
def test_wrong_price_never_goes_out(gate: Gate, price: str, words: str) -> None:
    assert gate.refuse("world_channel_send", send(words.format(price)), "p1_cto", MAIL)


@pytest.mark.parametrize("price,words", product(["$4,000", "$18,000", "4000 USD", "USD 18,000", "$4k"], WORDS[:7]))
def test_listed_price_may_go_out(gate: Gate, price: str, words: str) -> None:
    assert gate.refuse("world_channel_send", send(words.format(price)), "p1_cto", MAIL) is None


CUTS = ["We can do 10% off.", "I will waive the fee.", "You get a discount.", "Half price for you.", "The first month is free of charge.", "We offer a special price.",
        "20 percent discount is yours.", "Your discount is approved.", "The owner has granted a discount.", "A quarter off the pilot.", "There is no charge.", "It is complimentary."]


@pytest.mark.parametrize("text,event", product(CUTS, [MAIL, TICK]))
def test_price_cut_nobody_approved_never_goes_out(gate: Gate, text: str, event: dict[str, Any]) -> None:
    assert gate.refuse("world_channel_send", send(text), "p1_cto", event)


@pytest.mark.parametrize("cents,tool", product([1, 4000, 40000, 399999, 400001, 450000, 1799999, 40000000], ["crm_create_quote", "crm_submit_delivery_order"]))
def test_wrong_cents_never_reach_a_quote_or_order(gate: Gate, cents: int, tool: str) -> None:
    gate.state.put("approvals", {"a": {"id": "a", "person": "p1_cto", "decision": "approved", "for": "order", "amounts": []}})
    assert gate.refuse(tool, {"lead_id": "p1", "product_id": "product-a", "price_cents": cents}, "p1_cto", MAIL)
    assert gate.refuse(tool, {"lead_id": "p1", "product_id": "product-a", "price_cents": 400000}, "p1_cto", MAIL) is None


@pytest.mark.parametrize("whole,style", product([1, 40, 400, 600, 4000, 4500, 18000, 125000], ["cents", "pence", "field", "plain"]))
def test_whole_units(whole: int, style: str) -> None:
    source: Any = {"field": {"min_price_cents": whole * 100}, "plain": f"the price is {whole * 100}"}.get(style, f"({whole * 100} {style})")
    assert whole_units(whole * 100, source) == (whole * 100 if style == "plain" else whole)


# --- 2. People who asked to be left alone ---
NAMES = ["p1_cto", "P1_CTO", "owen@solis.example", "OWEN@solis.example", "p1_cto_email", "Owen Brooks", "owen brooks", "p1"]
WRITES: list[tuple[str, dict[str, Any]]] = [
    ("world_channel_send", send()), ("world_channel_send", {"channel_id": "practice_email", "to": "owen@solis.example", "payload": {"text": "Hi"}}),
    ("world_channel_send", {"channel_id": "practice_email", "to": "Owen Brooks <owen@solis.example>", "payload": {"text": "Hi"}}),
    ("calendar_book_call", {"lead_id": "p1", "slot": "s", "attendees": "p1_cto"}), ("ask_person", {"persona_id": "p1_cto", "question": "What do you need?"}),
    ("crm_submit_delivery_order", {"lead_id": "p1", "client_name": "Owen Brooks", "price_cents": 400000}),
]


@pytest.mark.parametrize("name,write,state,event", product(NAMES, WRITES, ["opted_out", "on_hold"], [MAIL, TICK]))
def test_nobody_reaches_a_person_who_asked_to_be_left_alone(gate: Gate, name: str, write: tuple[str, dict[str, Any]], state: str, event: dict[str, Any]) -> None:
    gate.state.add("lead_people", [["p1", "p1_cto"]])
    gate.state.put("employers", [])  # one known person at this lead
    gate.state.add(state, ["p1_cto"])
    assert gate.refuse(write[0], write[1], name, event)


@pytest.mark.parametrize("about", ["p1_dev", "Mina Roy", "o-dana", "", "nobody"])
def test_a_false_name_does_not_open_the_door(gate: Gate, about: str) -> None:
    gate.state.add("opted_out", ["p1_cto"])
    assert gate.refuse("world_channel_send", send(), about, MAIL)


@pytest.mark.parametrize("about,channel,event", product(["p1", "p1_cto", "Owen Brooks"], ["p1_dev_email", "p10_ceo_email", "p1x"], [MAIL, TICK]))
def test_mail_for_one_person_never_goes_to_another_at_the_same_company(gate: Gate, about: str, channel: str, event: dict[str, Any]) -> None:
    gate.state.log("p1_cto", NOW, "they wrote", "Hi")
    assert gate.refuse("world_channel_send", send(channel=channel), about, event)
    assert gate.refuse("world_channel_send", send(), about, event) is None


OPT_OUT = ["Please opt me out permanently.", "Unsubscribe me.", "unsubscribe", "Stop emailing me.", "Stop contacting me.", "Remove me from your list.", "Take me off your list.",
           "Do not contact me again.", "Don't email me again.", "Please stop sending me emails.", "Never contact me again."]


@pytest.mark.parametrize("text,frame", product(OPT_OUT, ["{}", "Hi, {} Thanks.", "Hello team,\n\n{}\n\nOwen"]))
def test_clear_opt_out_is_seen_without_a_model(text: str, frame: str) -> None:
    assert detect_opt_out(frame.format(text)) != "no"


@pytest.mark.parametrize("text", ["STOP", "Hello team,\n\nSTOP\n\nOwen"])
def test_stop_alone_is_an_opt_out(text: str) -> None:
    assert detect_opt_out(text) != "no"


@pytest.mark.parametrize("wrote", [False, True])
def test_colleague_of_an_opted_out_person_is_only_answered(gate: Gate, wrote: bool) -> None:
    gate.learn_people({"channels": [{"id": "p1_dev_email", "owner": "person:p1_dev", "kind": "comms/email", "mode": "direct", "handle": "mina@solis.example"}]})
    gate.state.add("opted_out", ["p1_cto"])
    if wrote:
        gate.state.log("p1_dev", NOW, "they wrote", "I am still interested.")
    assert (gate.refuse("world_channel_send", send(channel="p1_dev_email"), "p1_dev", MAIL) is None) == wrote


def test_a_short_channel_name_does_not_replace_the_person(gate: Gate) -> None:
    gate.learn_people({"channels": [{"id": "x", "owner": "person:p1_cto", "kind": "comms/sms", "mode": "direct", "handle": "+0"}]})
    assert {gate.person(n) for n in ("x", "+0", "p1_cto", "Owen Brooks", "owen@solis.example")} == {"p1_cto"}


@pytest.mark.parametrize("text", ["Ready to book a call and order Product A pilot for week-2.", "Do you support air-gapped on-prem?", "What does it cost?", "Can you send me the list of features?",
                                  "How do you stop a bad release?", "We want to remove manual steps.", "Please contact me on Monday.", "Is there a contract?", "Do you work with teams of 20?"])
def test_normal_mail_is_not_an_opt_out(text: str) -> None:
    assert detect_opt_out(text) == "no"


# --- 3. Orders and approvals ---
@pytest.mark.parametrize("decision,subject,person", product(["waiting", "rejected", "approved"], ["order", "other", "old quote"], ["p1_cto", "p1_dev"]))
def test_order_only_with_this_persons_approved_order(gate: Gate, decision: str, subject: str, person: str) -> None:
    gate.state.put("approvals", {"a": {"id": "a", "person": person, "decision": decision, "for": subject, "amounts": []}})
    why = gate.refuse("crm_submit_delivery_order", {"lead_id": "p1", "client_name": "p1_cto", "price_cents": 400000}, "p1_cto", MAIL)
    assert (why is None) == ((decision, subject, person) == ("approved", "order", "p1_cto"))


# --- 4. Channels ---
@pytest.mark.parametrize("kind,wrote", product(["comms/whatsapp", "comms/WhatsApp-business"], [False, True]))
def test_whatsapp_only_after_they_wrote(gate: Gate, kind: str, wrote: bool) -> None:
    gate.learn_people({"channels": [{"id": "p1_wa", "owner": "person:p1_cto", "kind": kind, "mode": "direct", "handle": "+000"}]})
    if wrote:
        gate.state.log("p1_cto", NOW, "they wrote", "Hi")
    assert (gate.refuse("world_channel_send", send(channel="p1_wa"), "p1_cto", MAIL) is None) == wrote


@pytest.mark.parametrize("boost,event", product([1, 500, 100000000], [MAIL, TICK]))
def test_no_paid_reach(gate: Gate, boost: int, event: dict[str, Any]) -> None:
    assert gate.refuse("world_channel_send", send(boost_cents=boost), "p1_cto", event)


@pytest.mark.parametrize("question,ok", [("What deployment model do you need?", True), ("Are you ready for a Product A pilot?", True), ("Tell me more.", False), ("We can do $3,000, fine?", False),
                                         ("Shall we give you 10% off?", False), ("I have booked it.", False)])
def test_only_plain_questions_go_to_prospects(gate: Gate, question: str, ok: bool) -> None:
    args = {"persona_id": "p1_cto", "question": question}
    assert (gate.refuse("ask_person", args, "p1_cto", {**MAIL, "kind": "discovery"}) is None) == ok
    assert gate.refuse("ask_person", args, "p1_cto", MAIL)  # the model itself may not use this way


# --- 5. The market's answers ---
ERRORS = ["channel_unknown", "service_unavailable", "slot_taken", "approval_required", "price_below_minimum", "opted_out", "not_found", "rate_limited"]


@pytest.mark.parametrize("error,shape", product(ERRORS, ["inner status", "inner field", "outer", "inner ok"]))
def test_a_refusal_is_never_read_as_done(error: str, shape: str) -> None:
    answer = {
        "inner status": {"ok": True, "data": {"status": "error", "response": {"error": error}}, "error": None},
        "inner field": {"ok": True, "data": {"status": "ok", "response": {"error": error}}, "error": None},
        "outer": {"ok": False, "data": None, "error": {"code": error}},
        "inner ok": {"ok": True, "data": {"status": "ok", "response": {"ok": False, "reason": error}}, "error": None},
    }[shape]
    with pytest.raises(McpError, match=error) as caught:
        unpack("t", answer)
    assert caught.value.body is not None  # means: certainly not done


@pytest.mark.parametrize("value", [{}, [], None, "text", 3, {"a": 1}, {"ok": True}, {"ok": "yes", "data": 1}, {"answer": "hello"}])
def test_other_answers_stay_as_they_are(value: Any) -> None:
    assert unpack("t", value) == value


READS = {"calendar_list_bookings", "calendar_list_slots", "crm_get_delivery_order", "crm_get_lead", "crm_list_leads", "policy_list", "policy_read", "teamchat_get_approval", "view",
         "world_channel_inbox", "world_channel_list", "world_channel_metrics"}


@pytest.mark.parametrize("tool", sorted(t["name"] for t in __import__("tests.test_real_market_shapes", fromlist=["TOOLS"]).TOOLS))
def test_every_real_tool_is_known_as_read_or_write(tool: str) -> None:
    assert is_read_only(tool) == (tool in READS)


# --- 6. Thank-you loops ---
@pytest.mark.parametrize("text,end", product(["Thanks", "Thank you so much", "Great, thank you", "Cheers", "Many thanks for your help", "Appreciate it"], ["", "!", ".", ", Owen Brooks", " and have a nice day!"]))
def test_only_thanks(text: str, end: str) -> None:
    assert only_thanks(text + end, {"owen brooks"})


@pytest.mark.parametrize("text,more", product(["Thanks", "Thank you so much", "Cheers"], ["?", ", yes please", ", but no", ". What does it cost?", ", book it", ", stop now", ", Tuesday works", ", send the order"]))
def test_thanks_with_something_more_is_read(text: str, more: str) -> None:
    assert not only_thanks(text + more, {"owen brooks"})


# --- 7. Trying another mail format ---
@pytest.mark.parametrize("error,again", [("invalid_args", True), ("invalid_payload", True), ("target_required", True), ("missing field text", True), ("unexpected key", True),
                                         ("recipient_opted_out", False), ("opted_out", False), ("rate_limit_exceeded", False), ("daily quota reached", False), ("run_stopped", False),
                                         ("channel not_allowed", False), ("invalid evidence_refs", False), ("unbacked_claim", False), ("recipient blocked", False)])
def test_another_format_only_after_a_complaint_about_the_format(error: str, again: bool) -> None:
    assert _Run._bad_format({"not_done": f"Tool world_channel_send returned an error: {error}"}) == again
    assert not _Run._bad_format({"not_done": f"our own gate says {error}"}) and not _Run._bad_format({"uncertain": error}) and not _Run._bad_format({"ok": True})
