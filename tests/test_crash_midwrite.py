"""Market agent: the power goes after the world took a mail and before the agent wrote that down."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from tests.test_market_agent import DAY1, Desk, mail


@pytest.mark.parametrize("kind", ["tick", "mail.received"])
def test_a_crash_right_after_sending_does_not_send_again(tmp_path: Path, monkeypatch: Any, kind: str) -> None:
    d = Desk(tmp_path)
    d.event("tick")
    state = d.state  # the file on disk; it outlives the restart
    real, cut = type(state).settle, []

    def power_cut(self: Any, key: str, status: str, result: str) -> None:
        if status == "done" and not cut and self.ledger(key=key)[0]["kind"] == "mail":
            cut.append(1)
            raise SystemExit("power cut")
        real(self, key, status, result)

    monkeypatch.setattr(type(state), "settle", power_cut)
    d.script.actions = [mail()]
    payload = {} if kind == "tick" else {"from_person": "p-helen", "subject": "Hi", "body": "Tell me more please, what does it cost?"}
    state.enqueue({"event_id": "e-cut", "kind": kind, "virtual_now": DAY1, "payload": payload})
    d.agent._runs["r"].wake()
    end = time.monotonic() + 10
    while not cut and time.monotonic() < end:
        time.sleep(0.05)
    assert cut and len(d.market.mails) == 1
    assert state.event_state("e-cut")[0] == "waiting" and state.ledger(kind="mail")[0]["status"] == "started"

    def reworded(v: Any) -> Any:  # a model does not write the same words twice
        return {k: reworded(x) for k, x in v.items()} if isinstance(v, dict) else f"{v} Best regards." if isinstance(v, str) and " " in v else v

    d.script.actions = [reworded(mail())]
    d.restart()
    d.door.resume()
    end = time.monotonic() + 10
    while state.event_state("e-cut")[0] != "handled" and time.monotonic() < end:
        time.sleep(0.05)
    assert state.event_state("e-cut")[0] == "handled" and len(d.market.mails) == 1
