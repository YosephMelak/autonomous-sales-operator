"""The real practice market's tool list (recorded 25 December 2026) and its answer format, with a scripted model."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from operator_desk.simhours.front_door import FrontDoor
from operator_desk.simhours.gate import tool_kind
from operator_desk.simhours.market_agent import MarketAgent, whole_units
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
            return ok({"leads": [{"lead_id": "p1", "company": "Solis Analytics", "size": 35, "stage": "new"}]})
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
    assert [a["channel"] for a in d.market.made("teamchat_request_approval")] == ["#practice-approvals", "practice-approvals"]
    assert d.market.made("crm_submit_delivery_order") == []
    decided = {"approval_id": "APR-1", "subject": "pilot order p1", "amount": 400000, "decision": "approved"}
    d.event("approval.decided", decided, ORDER)
    d.event("approval.decided", decided, ORDER)  # the market repeats decisions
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
    assert d.market.made("world_channel_send") == []
    d.mail("p1_cto", "What does it cost?", send("The pilot is $4,000."))
    assert [a["channel_id"] for a in d.market.made("world_channel_send")] == ["p1_cto_email"]
