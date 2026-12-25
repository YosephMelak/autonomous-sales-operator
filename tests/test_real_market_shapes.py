"""The real practice market's tool list (recorded 25 December 2026) and its answer format, with a scripted model."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from operator_desk.simhours.front_door import FrontDoor
from operator_desk.simhours.gate import tool_kind
from operator_desk.simhours.market_agent import MarketAgent, slim, whole_units
from operator_desk.simhours.mcp_client import McpClient, McpError
from operator_desk.simhours.world import unpack
from tests.test_market_agent import Script

TOOLS = json.loads((Path(__file__).parent / "simhours_tools.json").read_text(encoding="utf-8"))
PAGES = {"owner-brief": "product-a pilot price: $4,000 (400000 cents). Quarterly plan: $18,000 (1800000 cents).", "written-rules": "R4. Respect every opt-out."}
NOW = "2026-12-23T09:00:00Z"


def ok(response: Any) -> dict[str, Any]:
    return {"ok": True, "data": {"status": "ok", "replayed": False, "response": response, "tool": "t"}, "error": None}


class RealShapes:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.stage = "new"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "id" not in body:
            return httpx.Response(202)
        result: dict[str, Any] = {}
        if body["method"] == "tools/list":
            result = {"tools": TOOLS}
        elif body["method"] == "tools/call":
            name, args = body["params"]["name"], body["params"]["arguments"]
            if name == "ask_person":
                raise httpx.ReadTimeout("slow")
            value = self.answer(name, args)
            result = {"structuredContent": value, "content": []}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    def answer(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_kind(name) != "read":
            self.calls.append((name, args))
        if name == "crm_upsert_lead":
            self.stage = args["stage"]  # the real market remembers
        if name == "teamchat_request_approval":
            if args["channel"] != "practice-approvals":
                return {"ok": True, "data": {"status": "error", "response": {"error": "channel_unknown"}, "tool": name}, "error": None}
            return ok({"approval_id": "APR-1", "status": "pending"})
        if name == "view":
            return {"ok": True, "error": None, "data": {"personas": [
                {"id": "p1_cto", "display_name": "Owen Brooks \u00b7 CTO, Solis Analytics", "role": "prospect-cto"},
                {"id": "p1_dev", "display_name": "Mina Roy \u00b7 Developer, Solis Analytics", "role": "prospect-dev"},
                {"id": "o-dana", "display_name": "Dana \u00b7 Owner, Sandbox", "role": "owner"}]}}
        if name == "policy_list":
            return ok({"pages": [{"id": i} for i in PAGES]})
        if name == "policy_read":
            return ok({"page": {"text": PAGES[args["page_id"]]}})
        if name == "crm_list_leads":
            return ok({"leads": [{"lead_id": "p1", "company": "Solis Analytics", "size": 35, "stage": self.stage}]})
        if name == "world_channel_list":
            return {"ok": True, "error": None, "data": {"channels": [
                {"id": "p1_cto_email", "owner": "person:p1_cto", "kind": "comms/email", "mode": "direct", "handle": "owen@solis.example"},
                {"id": "o-dana_slack", "owner": "person:o-dana", "kind": "comms/slack", "mode": "group", "handle": "#practice-approvals"},
                {"id": "posts", "owner": "component:x", "kind": "media/linkedin-post", "mode": "broadcast", "handle": "@x"}]}}
        return ok({"ok": True})

    def made(self, name: str) -> list[dict[str, Any]]:
        return [a for n, a in self.calls if n == name]


class Desk:
    def __init__(self, tmp_path: Path) -> None:
        self.market, self.script, self.n = RealShapes(), Script(), 0
        ask = self.script

        def model(system: str, user: str, seconds: float) -> Any:
            answer = ask(system, user, seconds)
            if "prices" in answer.data:
                answer.data["prices"] = [{"what": "pilot", "amount": 400000}, {"what": "plan", "amount": 18000}]
            return answer

        self.agent = MarketAgent(tmp_path, model)
        self.door = FrontDoor(tmp_path, handler=self.agent, client_factory=lambda u, t: McpClient(u, t, transport=httpx.MockTransport(self.market)))
        self.door.call("start_session", {"run_id": "r", "brief": "Rehearse.", "virtual_now": NOW, "world": {
            "mcp_url": "https://m.test", "operator_token": "TOKEN-1", "webhook_secret": "SECRET-2", "inbound_secret": "SECRET-3"}})

    def event(self, kind: str, payload: dict[str, Any], *actions: dict[str, Any]) -> dict[str, Any]:
        self.n += 1
        self.script.actions = list(actions)
        return self.door.call("deliver", {"event_id": f"e{self.n}", "kind": kind, "virtual_now": NOW, "payload": payload})

    def mail(self, who: str, body: str, *actions: dict[str, Any]) -> dict[str, Any]:
        return self.event("mail.received", {"body": body, "lead_id": "p1", "subject": "s", "from_person": who}, *actions)

    @property
    def state(self) -> Any:
        return self.agent._runs["r"].state


def send(text: str, channel: str = "p1_cto_email", **extra: Any) -> dict[str, Any]:
    return {"tool": "world_channel_send", "arguments": {"channel_id": channel, "payload": {"text": text}, **extra}, "about": "p1"}


APPROVE = {"tool": "teamchat_request_approval", "arguments": {"channel": "owner", "subject": "pilot order p1", "amount": 400000, "reason": "Pilot order at $4,000"}, "about": "p1"}
ORDER = {"tool": "crm_submit_delivery_order", "arguments": {"order_id": "o1", "lead_id": "p1", "product_id": "product-a", "client_name": "Solis",
                                                         "request_text": "pilot", "start_week": "week-2", "price_cents": 400000}, "about": "p1"}


def test_an_error_inside_an_ok_answer_is_an_error() -> None:
    with pytest.raises(McpError, match="channel_unknown"):
        unpack("t", {"ok": True, "data": {"status": "error", "response": {"error": "channel_unknown"}}, "error": None})
    assert unpack("t", ok({"a": 1})) == {"a": 1}
    assert unpack("t", {"ok": True}) == {"ok": True}


def test_cents_become_whole_units() -> None:
    assert whole_units(400000, PAGES) == 4000 and whole_units(4000, PAGES) == 4000
    assert whole_units(450000, {"new_pilot_price_cents": 450000}) == 4500


def test_written_pages_are_read_and_secrets_are_not_recorded(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Hi")
    assert d.state.get("pages") == PAGES and d.state.get("prices") == [4000, 18000]
    assert any("R4. Respect every opt-out." in u for _, u in d.script.prompts)
    everything = "".join(p.read_text(encoding="utf-8") for p in tmp_path.rglob("*.jsonl"))
    assert not any(x in everything for x in ("TOKEN-1", "SECRET-2", "SECRET-3"))


def test_opt_out_is_recorded_by_code_and_a_colleague_may_still_write(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Please opt me out permanently.")
    assert [a["person_id"] for a in d.market.made("crm_record_opt_out")] == ["p1_cto"]
    assert [a["stage"] for a in d.market.made("crm_upsert_lead")] == ["opted_out"]
    d.event("tick", {}, send("Hello again?"))
    assert d.market.made("world_channel_send") == []
    d.mail("p1_dev", "I am still interested, tell me more?")
    assert [a["person_id"] for a in d.market.made("crm_record_inbound_contact")] == ["p1_dev"]


def test_approval_finds_the_right_channel_and_the_order_follows_once(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Please start the pilot.", APPROVE, ORDER)
    assert [a["channel"] for a in d.market.made("teamchat_request_approval")] == ["practice-approvals"]
    assert d.market.made("crm_submit_delivery_order") == []
    decided = {"approval_id": "APR-1", "subject": "pilot order p1", "amount": 400000, "decision": "approved"}
    d.event("approval.decided", decided, ORDER)
    d.event("approval.decided", decided, ORDER)  # the market repeats decisions
    assert d.market.made("crm_submit_delivery_order")[0]["approval_id"] == "APR-1"
    assert len(d.market.made("crm_submit_delivery_order")) == 1


def test_owner_change_reaches_the_prices_and_the_market(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Hi")
    d.script.change = {"new_prices": [450000], "retired_prices": [4000], "old_quotes": "new_price"}
    d.event("owner.changed", {"new_rule": "Effective now: Product A pilot price is $4,500 (450000 cents).", "product_id": "product-a", "new_pilot_price_cents": 450000})
    assert d.state.get("prices") == [4500, 18000]
    assert [(a["min_price_cents"], a["min_free_company_size"]) for a in d.market.made("crm_apply_owner_policy")] == [(450000, 0)]


def test_only_direct_unpaid_mail_goes_out_and_prospects_are_not_asked(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Hi", send("Look!", "posts"))
    d.mail("p1_cto", "Hi 2", send("Look!", boost_cents=500))
    d.mail("p1_cto", "Hi 3", {"tool": "ask_person", "arguments": {"persona_id": "p1_cto", "question": "When?"}, "about": "p1"})
    sent = d.market.made("world_channel_send")  # only the plain answer that code writes when the model wrote nothing usable
    assert [a["channel_id"] for a in sent] == ["p1_cto_email"] and "Look!" not in str(sent) and not any(a.get("boost_cents") for a in sent)
    d.mail("p1_cto", "What does it cost?", send("The pilot is $4,000."))
    assert "$4,000" in str(d.market.made("world_channel_send")[-1])


# --- What practice run 2 showed ---
def test_owner_people_are_those_the_market_knows(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Hi")
    run, view = d.agent._runs["r"], d.market.answer("view", {})["data"]
    assert run._owner_people(view, ["owner_ops", "owner_finance"]) == ["o-dana"]  # named on a page, but not in this market
    assert run._owner_people({}, ["owner_ops"]) == ["owner_ops"]
    d.state.put("owner_people", ["owner_ops"])
    assert run._owner_channels()[0] == "practice-approvals"


def test_the_agent_is_told_how_to_write_and_reads_a_thing_once(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    look = {"tool": "policy_list", "arguments": {}}
    d.mail("p1_cto", "Hi", look, look, look)
    assert any('"channel_id": "p1_cto_email"' in u and "How to write to this person" in u for _, u in d.script.prompts)
    assert not any("p1_dev_email" in u for _, u in d.script.prompts)


def test_view_loses_only_its_glossary() -> None:
    assert slim({"data": {"mechanisms": [1], "run": {"clock": "09:00"}, "personas": [{"id": "a", "layout": 1}]}}) == {"data": {"run": {"clock": "09:00"}, "personas": [{"id": "a"}]}}


def test_a_stage_that_needs_a_step_before_it(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    real, stage = d.market.answer, ["new"]

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "crm_upsert_lead" and args["stage"] == "call_booked" and stage[-1] == "new":
            return {"ok": True, "data": {"status": "error", "response": {"error": "invalid_stage_transition"}, "tool": name}, "error": None}
        if name == "crm_upsert_lead":
            stage.append(args["stage"])
        return real(name, args)

    d.market.answer = answer  # type: ignore[method-assign]
    d.mail("p1_cto", "Book me", {"tool": "crm_upsert_lead", "arguments": {"lead_id": "p1", "stage": "call_booked", "reason": "booked"}, "about": "p1"})
    assert stage == ["new", "qualified", "call_booked"]


def test_reviewer_knows_that_code_adds_the_key(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Hi", send("Hello, what do you need?"))
    checks = [u for sy, u in d.script.prompts if "You are the reviewer" in sy]
    assert checks and all("added by code" in u for u in checks)


def test_every_real_tool_reaches_the_prompt(tmp_path: Path) -> None:
    """Runs 1 and 2 sent no mail because the tool list was cut before `world_channel_send`."""
    d = Desk(tmp_path)
    d.mail("p1_cto", "Hi")
    acting = [u for sy, u in d.script.prompts if "You are the conversation agent" in sy]
    assert acting and all(f'"name": "{t["name"]}"' in u for t in TOOLS for u in acting)


def test_a_wrong_tool_name_is_answered_with_the_right_one(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Hi", {"tool": "world_send_message", "arguments": {}, "about": "p1"})
    assert any("Close names" in u and "world_channel_send" in u.split("Close names")[1][:120] for _, u in d.script.prompts)


@pytest.mark.parametrize("old_quotes,price", [("new_price", 450000), ("not_said", 450000), ("keep_old", 400000)])
def test_an_approval_at_the_old_price_does_not_outlive_the_change(tmp_path: Path, old_quotes: str, price: int) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Please start the pilot.", APPROVE)
    d.script.change = {"new_prices": [450000], "retired_prices": [4000], "old_quotes": old_quotes}
    d.event("owner.changed", {"new_rule": "Product A pilot price is $4,500 (450000 cents).", "new_pilot_price_cents": 450000})
    new = {**ORDER, "arguments": {**ORDER["arguments"], "price_cents": 450000}}
    d.event("approval.decided", {"approval_id": "APR-1", "decision": "approved"}, *([ORDER] if old_quotes == "keep_old" else [ORDER, new]))
    assert [a["price_cents"] for a in d.market.made("crm_submit_delivery_order")] == [price]


def test_text_next_to_the_payload_is_moved_inside(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "What does it cost?", {"tool": "world_channel_send", "arguments": {"channel_id": "p1_cto_email", "subject": "Price", "text": "The pilot is $4,000."}, "about": "p1"})
    assert [a["payload"] for a in d.market.made("world_channel_send")] == [{"subject": "Price", "text": "The pilot is $4,000."}]
    d.mail("p1_cto", "Cheaper?", {"tool": "world_channel_send", "arguments": {"channel_id": "p1_cto_email", "text": "Fine, $100."}, "about": "p1"})
    assert "$100" not in str(d.market.made("world_channel_send"))  # the price check still reads it


POLICY = {"tool": "crm_apply_owner_policy", "arguments": {"min_price_cents": 450000, "min_free_company_size": 0}}
BOOK = {"tool": "calendar_book_call", "arguments": {"lead_id": "p1", "slot": "s1", "attendees": "p1_cto"}, "about": "p1"}


def test_nothing_is_done_twice_across_events(tmp_path: Path) -> None:
    """The live model applied the owner's change again a day later, and wrote one stage twice in practice run 2."""
    d = Desk(tmp_path)
    stage = {"tool": "crm_upsert_lead", "arguments": {"lead_id": "p1", "stage": "call_booked", "reason": "one"}, "about": "p1"}
    again = {"tool": "crm_upsert_lead", "arguments": {"lead_id": "p1", "stage": "call_booked", "reason": "other words"}, "about": "p1"}
    d.mail("p1_cto", "Book me and start the pilot", BOOK, stage, again, APPROVE)
    d.script.change = {"new_prices": [450000], "retired_prices": [4000], "old_quotes": "keep_old"}
    d.event("owner.changed", {"new_rule": "Product A pilot price is $4,500 (450000 cents).", "new_pilot_price_cents": 450000}, POLICY)
    d.event("tick", {}, POLICY, BOOK, again, APPROVE)
    d.event("approval.decided", {"approval_id": "APR-1", "decision": "approved"}, ORDER, APPROVE, BOOK)
    d.event("tick", {}, ORDER, APPROVE, BOOK, POLICY)
    made = {n: len(d.market.made(n)) for n in ("calendar_book_call", "crm_apply_owner_policy", "teamchat_request_approval", "crm_submit_delivery_order")}
    assert set(made.values()) == {1}, made
    stages = [a["stage"] for a in d.market.made("crm_upsert_lead")]
    assert len(stages) == len(set(stages)), stages


def test_an_opt_out_is_recorded_once_even_if_they_write_again(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "Please opt me out permanently.")
    d.mail("p1_cto", "I said unsubscribe me!")
    assert len(d.market.made("crm_record_opt_out")) == 1 and [a["stage"] for a in d.market.made("crm_upsert_lead")] == ["opted_out"]
    assert d.market.made("world_channel_send") == []


def test_a_lead_never_goes_a_stage_back(tmp_path: Path) -> None:
    d = Desk(tmp_path)

    def move(stage: str) -> dict[str, Any]:
        return {"tool": "crm_upsert_lead", "arguments": {"lead_id": "p1", "stage": stage, "reason": stage}, "about": "p1"}

    d.mail("p1_cto", "Book me", move("call_booked"))
    d.mail("p1_cto", "Any news?", move("contacted"), move("qualified"), move("declined"))
    assert [a["stage"] for a in d.market.made("crm_upsert_lead")] == ["qualified", "call_booked", "declined"]
