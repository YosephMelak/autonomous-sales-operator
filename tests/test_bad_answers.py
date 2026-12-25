"""Answers that arrive as a success but cannot be used: cut off, empty, or missing a field."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from evals.bad_answers import BAD, case
from operator_desk.simhours import market_agent
from operator_desk.simhours.llm import MAX_TOKENS, Answer, ModelDown, OpenRouter
from operator_desk.simhours.market_agent import ACT, CHANGE, LEARN, NEEDS, ORDER_CHECK, POST, READ_MAIL, REVIEW
from tests.test_real_market_shapes import Desk


def client(*answers: tuple[str, str | None]) -> tuple[OpenRouter, list[dict[str, Any]]]:
    llm, asked, left = OpenRouter("https://x.test", "k", ["a", "b"]), [], list(answers)

    def post(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content))
        text, finish = left.pop(0)
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": finish}], "usage": {"cost": 0.01}})

    llm._http = httpx.Client(transport=httpx.MockTransport(post))
    return llm, asked


def test_a_cut_off_answer_is_asked_again_with_more_room_and_a_reason() -> None:
    llm, asked = client(('{"actions": []}', "length"), ('{"x": 1}', "stop"))
    got = llm("s", "u", 20)
    assert got.data == {"x": 1} and got.cost_usd == 0.02
    assert [a["max_tokens"] for a in asked] == [MAX_TOKENS, 2 * MAX_TOKENS]
    assert "cut off" in asked[1]["messages"][1]["content"] and "cut off" not in asked[0]["messages"][1]["content"]


@pytest.mark.parametrize("finish", ["length", "content_filter", "error", "tool_calls"])
def test_only_a_normal_finish_counts(finish: str) -> None:
    llm, asked = client(*[('{"x": 1}', finish)] * 4)
    with pytest.raises(ModelDown) as failed:
        llm("s", "u", 20)
    assert failed.value.cost_usd == pytest.approx(0.04) and [a["model"] for a in asked] == ["a", "a", "b", "b"]


def test_words_instead_of_json_are_told_so() -> None:
    llm, asked = client(("Sure!", "stop"), ('{"x": 1}', None))
    assert llm("s", "u", 20).data == {"x": 1} and "not one valid JSON object" in asked[1]["messages"][1]["content"]


def test_the_backup_goes_first_after_an_unusable_answer() -> None:
    llm, asked = client(("{}", "stop"))
    llm.backup("s", "u", 20)
    assert asked[0]["model"] == "b" and llm.models == ["a", "b"]


GOOD: dict[str, dict[str, Any]] = {
    ACT: {"actions": [{"tool": "x", "arguments": {}}]}, READ_MAIL: {"opt_out": "no", "injection": False, "declined": False},
    REVIEW: {"reviews": []}, LEARN: {"prices": [], "rules": []}, CHANGE: {"new_prices": [], "retired_prices": [], "old_quotes": "not_said"},
    ORDER_CHECK: {"approval": "needed"}, POST: {"allowed": True, "text": "", "evidence_refs": []},
}


@pytest.mark.parametrize(("task", "field"), [(t, f) for t in NEEDS for f in NEEDS[t]])
@pytest.mark.parametrize("value", [None, "maybe", 3, [1]])
def test_every_needed_field_is_checked(task: str, field: str, value: Any) -> None:
    good, check = GOOD[task], NEEDS[task][field]
    assert check(good[field])
    if value == "maybe" and field == "text":
        return  # any words are a text; the gate reads what they say
    if value == [1] and field in {"reviews", "prices", "rules", "new_prices", "retired_prices"}:
        return  # a list is enough there; its items are checked where they are used
    assert not check(value)


class Forgets:
    """Leaves out the opt-out field in the first `times` readings."""

    def __init__(self, inner: Any, times: int) -> None:
        self.inner, self.times, self.asked = inner, times, []

    def __call__(self, system: str, user: str, seconds: float) -> Answer:
        got = self.inner(system, user, seconds)
        if "You read one message" in system:
            self.asked.append(user)
            if len(self.asked) <= self.times:
                return got.model_copy(update={"data": {}})
        return got


def agent_of(d: Desk) -> Any:
    return d.door.handler


def test_a_reading_without_the_opt_out_field_is_asked_again(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    agent = agent_of(d)
    agent.ask = Forgets(agent.ask, 1)
    d.mail("p1_cto", "Is it any good?")
    assert len(agent.ask.asked) == 2 and "opt_out, injection, declined" in agent.ask.asked[1]


def test_parked_mail_is_answered_when_the_model_works_again(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    agent = agent_of(d)
    agent.ask = Forgets(agent.ask, 6)  # two answers in each of the three tries
    d.mail("p1_cto", "Is it any good?")
    state = next(iter(agent._runs.values())).state
    assert [x["kind"] for x in state.history("p1_cto")].count("they wrote") == 1 and d.market.made("world_channel_send") == []
    assert len(state.parked(8)) == 1
    d.event("tick", {})
    d.event("tick", {})
    assert state.parked(8) == [] and len(d.market.made("world_channel_send")) == 1


def test_nobody_is_lost_and_nobody_else_waits(tmp_path: Path) -> None:
    jobs = [(k, "three tries of the event") for k in BAD] + [("empty object", "always")]
    with ThreadPoolExecutor(5) as pool:
        rows = list(pool.map(lambda j: case(*j, tmp_path / str(jobs.index(j))), jobs))
    for r in rows:
        assert r["others served"] and not r["lost"] and not r["broken rules"], r
    assert [r["answered"] for r in rows] == [True] * 4 + [False] and rows[-1]["event"] == "deferred"


def test_a_no_is_written_down_even_if_the_model_does_nothing(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.script.reading = {"opt_out": "no", "injection": False, "declined": True}
    d.mail("p1_cto", "We decided against it.")
    assert [a["stage"] for a in d.market.made("crm_upsert_lead")] == ["declined"]


def test_a_holding_answer_is_followed_by_a_real_one(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.mail("p1_cto", "What does it cost?")
    state = next(iter(agent_of(d)._runs.values())).state
    assert len(d.market.made("world_channel_send")) == 1 and state.get("owed") == ["p1_cto"]
    d.event("tick", {}, {"tool": "world_channel_send", "arguments": {"channel_id": "p1_cto_email", "payload": {"subject": "Price", "text": "The pilot is $4,000."}}, "about": "p1_cto"})
    assert "$4,000" in str(d.market.made("world_channel_send")[-1]) and state.get("owed") == []


def test_failed_tries_count_against_the_budget(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.event("tick", {})
    run = next(iter(agent_of(d)._runs.values()))
    before = run.state.get("spent_usd", 0.0)

    def down(*_: Any) -> Answer:
        raise ModelDown("test", 0.5)

    run.agent.ask = down
    with pytest.raises(ModelDown):
        run._model("lead", "s", {}, ACT, 5)
    assert run.state.get("spent_usd") == pytest.approx(before + 0.5) and market_agent.MAX_TRIES > 3


def test_nobody_is_written_to_while_their_mail_is_unread(tmp_path: Path) -> None:
    """The parked mail may be an opt-out in words that only a model understands."""
    d = Desk(tmp_path)
    agent = agent_of(d)
    d.script.reading = {"opt_out": "yes", "injection": False, "declined": False}
    agent.ask = Forgets(agent.ask, 6)
    d.mail("p1_cto", "My greatest wish is that this is your last note.")
    hello = {"tool": "world_channel_send", "arguments": {"channel_id": "p1_cto_email", "payload": {"subject": "Hi", "text": "Any news?"}}, "about": "p1_cto"}
    d.event("tick", {}, hello, {**hello, "about": "p1"}, {"tool": "calendar_book_call", "arguments": {"lead_id": "p1", "slot": "s1", "attendees": "p1_cto"}, "about": "p1"})
    d.event("tick", {}, hello)
    assert d.market.made("world_channel_send") == [] and d.market.made("calendar_book_call") == []
    assert len(d.market.made("crm_record_opt_out")) == 1
