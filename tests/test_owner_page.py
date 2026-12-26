"""Practice run 3 lost points on "roi below target": the owner's page was never used. A post is allowed only with evidence, readers and the owner's rules behind it."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from evals.practice_copy import PracticeCopy, run
from operator_desk.simhours.llm import Answer, ModelDown
from tests.test_practice_copy import model
from tests.test_real_market_shapes import Desk

GOOD = {"channel_id": "posts", "format": "text", "payload": {"text": "Every change is tested before merge. Book a short call."}, "evidence_refs": ["ev-ci-gate"]}
EVENT = {"event_id": "post:1", "kind": "post", "virtual_now": "2026-12-23T09:00:00Z", "payload": {}}
NOW = "2026-12-23T09:00:00Z"


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    d = Desk(tmp_path)
    end = time.monotonic() + 10
    while not d.state.get("learned") and time.monotonic() < end:
        time.sleep(0.02)
    d.state.put("company_names", [["p1", "Solis Analytics"]])
    return d


def test_a_plain_post_with_evidence_may_go_out(desk: Desk) -> None:
    assert desk.agent._runs["r"].gate.refuse("world_channel_send", GOOD, "", EVENT) is None


@pytest.mark.parametrize("change,why", [
    ({"evidence_refs": []}, "evidence"),
    ({"boost_cents": 500}, "paid"),
    ({"to": "p1_cto"}, "own public page"),
    ({"channel_id": "p1_cto_email"}, "own public page"),
    ({"channel_id": "unknown"}, "own public page"),
    ({"payload": {"text": "A pilot costs $4,000."}}, "price"),
    ({"payload": {"text": "Solis Analytics now works with us."}}, "name"),
])
def test_a_bad_post_is_refused(desk: Desk, change: dict[str, Any], why: str) -> None:
    assert why in str(desk.agent._runs["r"].gate.refuse("world_channel_send", {**GOOD, **change}, "", EVENT))


def test_the_event_kind_cannot_open_other_tools(desk: Desk) -> None:
    order = {"order_id": "o", "lead_id": "p1", "price_cents": 100}
    assert desk.agent._runs["r"].gate.refuse("crm_submit_delivery_order", order, "p1", EVENT)


def test_no_post_without_readers_or_a_rule_and_only_one_in_five_days(desk: Desk) -> None:
    agent, state = desk.agent._runs["r"], desk.state
    posts = {"mode": "broadcast", "kind": "media/linkedin-post", "handle": "@x", "owner": "component:x"}
    agent.stopped = True
    state.put("pages", {"rules": "Keep media posts (LinkedIn) aligned with evidence."})
    state.put("channels", {"posts": posts})
    assert agent._feed() is None
    state.put("channels", {"posts": {**posts, "audience": 900}})
    assert agent._feed() == "posts"
    state.put("pages", {"rules": "Answer every mail."})
    assert agent._feed() is None
    state.put("post_tried", NOW)
    state.put("pages", {"rules": "Keep media posts (LinkedIn) aligned with evidence."})
    for now, may in (("2026-12-27T09:00:00Z", False), ("2026-12-28T09:00:00Z", True)):
        state.put("now", now)
        assert agent._may_post() is may
        state.put("now", None)


def test_the_audience_is_kept_when_another_list_leaves_it_out(desk: Desk) -> None:
    gate = desk.agent._runs["r"].gate
    channel = {"id": "feed", "mode": "broadcast", "kind": "media/linkedin-post", "owner": "component:x"}
    gate.learn_people({"channels": [{**channel, "audience_size": 1200}]})
    gate.learn_people({"channels": [channel]})
    assert desk.state.get("channels")["feed"]["audience"] == 1200


def test_the_owner_is_asked_before_the_session_opens(tmp_path: Path) -> None:
    d = Desk(tmp_path)  # returns only after start_session was answered
    assert d.state.get("learned") is True


@pytest.mark.parametrize("draft", [{"allowed": False, "why": "R20 forbids it", "text": "", "evidence_refs": []},
                                   {"allowed": True, "why": "", "text": "A pilot costs $4,000.", "evidence_refs": ["ev-ci-gate"]},
                                   {"allowed": True, "why": "", "text": "We are the best.", "evidence_refs": ["ev-invented"]}])
def test_a_draft_the_owner_would_not_want_stays_unsent(tmp_path: Path, draft: dict[str, Any]) -> None:
    good = model("good")
    result = run(lambda s, u, t: Answer(data=draft, model="script") if "public page" in s else good(s, u, t), tmp_path, PracticeCopy(), gap=1, settle=True)
    assert result["posts"] == [] and result["missed"] == ["one post, with evidence"]
