"""Operator contract v1, tested against a fake Sim Hours. The real service has not been used here."""

from __future__ import annotations

import base64
import json
import queue
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from operator_desk.server.app import create_app
from operator_desk.simhours.front_door import FrontDoor
from operator_desk.simhours.mcp_client import McpClient
from operator_desk.simhours.relay import RelayWorker, load_env, read_call
from operator_desk.simhours.signing import sign
from operator_desk.simhours.world import RunStopped, is_reachable, is_read_only

REPO_ROOT = Path(__file__).resolve().parent.parent
NOW = "2026-12-25T09:00:00Z"
TOKEN = "op-token-value"


def start_args(run_id: str = "run-1", url: str = "https://world.test/mcp") -> dict[str, Any]:
    return {
        "run_id": run_id, "client_name": "C", "brief": "Sell.", "goal": {"text": "calls", "measure": "calls"},
        "world": {"mcp_url": url, "operator_token": TOKEN, "expires_at": NOW}, "virtual_now": NOW,
    }


def event(event_id: str = "e1", kind: str = "tick") -> dict[str, Any]:
    return {"event_id": event_id, "kind": kind, "virtual_now": NOW, "payload": {}}


class FakeMcp:
    """A Streamable HTTP MCP server that lives inside an httpx transport."""

    def __init__(self, tools: dict[str, Any], *, sse: bool = False) -> None:
        self.tools, self.sse = tools, sse
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.auth: set[str] = set()

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.auth.add(request.headers["authorization"])
        body = json.loads(request.content)
        if "id" not in body:
            return httpx.Response(202)
        if body["method"] == "initialize":
            result: dict[str, Any] = {"protocolVersion": "2025-03-26"}
        elif body["method"] == "tools/list":
            result = {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in self.tools]}
        else:
            name, args = body["params"]["name"], body["params"]["arguments"]
            self.calls.append((name, args))
            value = self.tools[name](args)
            if isinstance(value, httpx.Response):
                return value
            result = {"structuredContent": value, "content": []}
        answer = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        if self.sse:
            text = f"event: message\ndata: {json.dumps(answer)}\n\n"
            return httpx.Response(200, text=text, headers={"content-type": "text/event-stream", "mcp-session-id": "s"})
        return httpx.Response(200, json=answer, headers={"mcp-session-id": "s"})


def make_door(tmp_path: Path, world: FakeMcp | None = None, handler: Any = None) -> FrontDoor:
    world = world or FakeMcp({"view": lambda a: {"brief": "b"}, "mail_send": lambda a: {"ok": True}})
    return FrontDoor(
        tmp_path / "sh", handler=handler, client_factory=lambda url, token: McpClient(url, token, transport=world.transport())
    )


def wait_for(check: Any, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


def recordings(tmp_path: Path) -> str:
    return "".join(f.read_text(encoding="utf-8") for f in (tmp_path / "sh" / "recordings").glob("*.jsonl"))


# --- Contract ---
def test_describe_uses_the_exact_contract_strings(tmp_path: Path) -> None:
    d = make_door(tmp_path).call("describe", {})
    assert (d["contract"], d["contract_version"]) == ("operator", "1")
    assert d["name"] and d["version"] and d["capabilities"] == ["observe_only"]


def test_start_twice_opens_one_session(tmp_path: Path) -> None:
    world = FakeMcp({"view": lambda a: {}})
    door = make_door(tmp_path, world)
    first = door.call("start_session", start_args())
    assert first["accepted"] is True
    assert door.call("start_session", start_args()) == first
    assert wait_for(lambda: "world_view" in recordings(tmp_path))
    assert [c[0] for c in world.calls] == ["view"]


def test_start_without_world_access_is_refused(tmp_path: Path) -> None:
    assert make_door(tmp_path).call("start_session", {**start_args(), "world": {}})["accepted"] is False


def test_event_is_handled_once_even_after_a_restart(tmp_path: Path) -> None:
    seen: list[str] = []

    def handler(ev: Any, session: Any, world: Any) -> tuple[str, str]:
        seen.append(ev["event_id"])
        return "handled", f"answer {len(seen)}"

    door = make_door(tmp_path, handler=handler)
    door.call("start_session", start_args())
    first = door.call("deliver", event())
    assert first == {"event_id": "e1", "status": "handled", "summary": "answer 1"}
    assert make_door(tmp_path, handler=handler).call("deliver", event()) == first
    assert seen == ["e1"]


def test_two_copies_at_the_same_moment_act_once(tmp_path: Path) -> None:
    seen: list[str] = []

    def slow(ev: Any, session: Any, world: Any) -> tuple[str, str]:
        seen.append(ev["event_id"])
        time.sleep(0.4)
        return "handled", "done"

    door = make_door(tmp_path, handler=slow)
    door.call("start_session", start_args())
    answers: list[Any] = []
    threads = [threading.Thread(target=lambda: answers.append(door.call("deliver", event()))) for _ in range(4)]
    for t in threads:
        t.start()
    assert wait_for(lambda: door.call("status", {}) == {"state": "working", "in_flight": ["e1"]}, 0.35)
    for t in threads:
        t.join()
    assert seen == ["e1"] and len(answers) == 4 and all(a == answers[0] for a in answers)
    assert door.call("status", {})["state"] == "idle"


def test_failed_event_can_be_retried(tmp_path: Path) -> None:
    tries: list[int] = []

    def flaky(ev: Any, session: Any, world: Any) -> tuple[str, str]:
        tries.append(1)
        if len(tries) == 1:
            raise RuntimeError("network")
        return "handled", "ok"

    door = make_door(tmp_path, handler=flaky)
    door.call("start_session", start_args())
    with pytest.raises(RuntimeError):
        door.call("deliver", event())
    assert door.call("deliver", event())["status"] == "handled"


def test_the_same_event_id_in_a_new_run_is_a_new_event(tmp_path: Path) -> None:
    runs: list[str] = []

    def handler(ev: Any, session: Any, world: Any) -> tuple[str, str]:
        runs.append(session["run_id"])
        return "handled", ""

    door = make_door(tmp_path, handler=handler)
    for run_id in ("run-1", "run-2"):
        door.call("start_session", start_args(run_id))
        door.call("deliver", event())
    assert runs == ["run-1", "run-2"]


# --- Stop ---
def test_no_write_after_stop(tmp_path: Path) -> None:
    world = FakeMcp({"view": lambda a: {}, "mail_send": lambda a: {"ok": True}})

    def handler(ev: Any, session: Any, w: Any) -> tuple[str, str]:
        w.call("mail_send", {"to": "x"})
        return "handled", "sent"

    door = make_door(tmp_path, world, handler)
    door.call("start_session", start_args())
    assert door.call("deliver", event("e1"))["status"] == "handled"
    kept = door.world("run-1")
    stopped = door.call("stop", {"stop_id": "s1", "reason": "r", "virtual_now": NOW})
    assert stopped == {"stopped": True, "open_actions": 0}
    assert door.call("stop", {"stop_id": "s1", "reason": "r", "virtual_now": NOW}) == stopped
    assert door.call("deliver", event("e2"))["status"] == "ignored"
    assert door.call("status", {})["state"] == "stopped"
    with pytest.raises(RunStopped):
        kept.call("mail_send", {"to": "y"})
    assert make_door(tmp_path, world, handler).call("deliver", event("e3"))["status"] == "ignored"
    assert [c for c in world.calls if c[0] == "mail_send"] == [("mail_send", {"to": "x"})]


def test_stop_in_the_middle_of_an_event(tmp_path: Path) -> None:
    writing = threading.Event()

    def send(args: dict[str, Any]) -> dict[str, Any]:
        writing.set()
        time.sleep(0.3)
        return {"ok": True}

    world = FakeMcp({"view": lambda a: {}, "mail_send": send})

    def handler(ev: Any, session: Any, w: Any) -> tuple[str, str]:
        for i in range(5):
            w.call("mail_send", {"n": i})
        return "handled", ""

    door = make_door(tmp_path, world, handler)
    door.call("start_session", start_args())
    answers: list[Any] = []
    t = threading.Thread(target=lambda: answers.append(door.call("deliver", event())))
    t.start()
    assert writing.wait(3)
    assert door.call("stop", {"stop_id": "s1"})["stopped"] is True
    count = len([c for c in world.calls if c[0] == "mail_send"])
    t.join()
    assert count == len([c for c in world.calls if c[0] == "mail_send"]) == 1
    assert answers[0]["status"] == "ignored"


@pytest.mark.parametrize("name", ["view", "crm_list_deals", "mail_get_thread", "calendar_search", "approval_status"])
def test_reads(name: str) -> None:
    assert is_read_only(name)


@pytest.mark.parametrize("name", ["mail_send", "set_status", "ask_person", "approval_request", "reply", "frobnicate", "deal_update"])
def test_everything_else_is_a_write(name: str) -> None:
    assert not is_read_only(name)


# --- World and secrets ---
def test_token_is_sent_to_the_world_but_never_recorded(tmp_path: Path) -> None:
    world = FakeMcp({"view": lambda a: {"brief": "secret rules"}}, sse=True)
    door = make_door(tmp_path, world)
    door.call("start_session", start_args())
    assert wait_for(lambda: "world_view" in recordings(tmp_path))
    door.call("deliver", {**event(), "payload": {"from": "helen"}})
    text = recordings(tmp_path)
    assert world.auth == {f"Bearer {TOKEN}"}
    assert TOKEN not in text and "helen" in text and "world_tools" in text


@pytest.mark.parametrize("url", ["http://example.com/mcp", "file:///etc/passwd", "world", ""])
def test_unreal_world_address_is_never_called(url: str) -> None:
    assert not is_reachable(url)


# --- Relay ---
class FakeRelay(FakeMcp):
    def __init__(self) -> None:
        self.inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self.replies: list[dict[str, Any]] = []
        self.acks: list[str] = []
        self.fail_polls = 0
        super().__init__({"endpoint_inbox_next": self._next, "endpoint_inbox_ack": self._ack, "endpoint_reply": self._reply})

    def _next(self, args: dict[str, Any]) -> Any:
        if self.fail_polls:
            self.fail_polls -= 1
            return httpx.Response(502)
        try:
            return {"item": self.inbox.get(timeout=0.1)}
        except queue.Empty:
            return {"item": None}

    def _ack(self, args: dict[str, Any]) -> dict[str, Any]:
        self.acks.append(args["message_id"])
        return {"acked": True}

    def _reply(self, args: dict[str, Any]) -> dict[str, Any]:
        self.replies.append(args)
        return {"status": "accepted"}

    def answer(self, message_id: str, seconds: float = 5.0) -> dict[str, Any]:
        assert wait_for(lambda: any(r["message_id"] == message_id for r in self.replies), seconds), f"no reply to {message_id}"
        return next(r for r in self.replies if r["message_id"] == message_id)


def run_relay(door: FrontDoor, relay: FakeRelay) -> tuple[RelayWorker, threading.Thread]:
    worker = RelayWorker(door, McpClient("https://relay.test", "relay-key", transport=relay.transport()), wait_s=0)
    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()
    return worker, thread


def test_whole_run_over_the_relay(tmp_path: Path) -> None:
    release, started = threading.Event(), threading.Event()

    def handler(ev: Any, session: Any, w: Any) -> tuple[str, str]:
        started.set()
        release.wait(5)
        return "handled", "ok"

    relay = FakeRelay()
    relay.fail_polls = 2  # the connection drops first
    worker, thread = run_relay(make_door(tmp_path, handler=handler), relay)
    try:
        relay.inbox.put({"message_id": "m1", "kind": "health"})
        assert relay.answer("m1")["output"]["contract"] == "operator"
        relay.inbox.put({"message_id": "m2", "kind": "call", "tool": "start_session", "args": start_args()})
        assert relay.answer("m2")["output"]["accepted"] is True
        item = {"message_id": "m3", "kind": "call", "tool": "deliver", "args": event()}
        relay.inbox.put(item)
        relay.inbox.put(item)  # offered twice
        assert wait_for(lambda: "m3" in relay.acks) and started.wait(5)  # received is not yet started
        relay.inbox.put({"message_id": "m4", "kind": "call", "tool": "status", "args": {}})
        assert relay.answer("m4")["output"]["state"] == "working"  # answered while the event is still running
        release.set()
        assert relay.answer("m3")["output"]["status"] == "handled"
        relay.inbox.put({"message_id": "m5", "kind": "call", "tool": "nonsense", "args": {}})
        assert relay.answer("m5")["error"]["code"] == "tool_error"
        relay.inbox.put({"message_id": "m6", "kind": "call", "tool": "stop", "args": {"stop_id": "s"}})
        assert relay.answer("m6")["output"]["stopped"] is True
    finally:
        release.set()
        worker.stop()
        thread.join(5)
    assert [r["message_id"] for r in relay.replies].count("m3") == 1


def test_wrong_relay_key_stops_with_a_clear_message(tmp_path: Path) -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(401))
    worker = RelayWorker(make_door(tmp_path), McpClient("https://relay.test", "bad", transport=transport), wait_s=0)
    worker.run()
    assert "SIMHOURS_RELAY_KEY" in str(worker.fatal)


@pytest.mark.parametrize(
    "item",
    [
        {"kind": "call", "tool": "deliver", "args": {"event_id": "e"}},
        {"kind": "call", "tool": "deliver", "payload": {"event_id": "e"}},
        {"kind": "call", "payload": {"name": "deliver", "arguments": {"event_id": "e"}}},
        {"kind": "call", "payload": json.dumps({"tool": "deliver", "input": {"event_id": "e"}})},
        {"kind": "call", "body": {"method": "tools/call", "params": {"name": "deliver", "arguments": {"event_id": "e"}}}},
    ],
)
def test_relay_item_shapes(item: dict[str, Any]) -> None:
    assert read_call({"message_id": "m", **item}) == ("deliver", {"event_id": "e"})


def test_env_file_does_not_override_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OD_TEST_A", "real")
    monkeypatch.setenv("OD_TEST_B", "x")
    monkeypatch.delenv("OD_TEST_B")
    (tmp_path / ".env").write_text("# c\nOD_TEST_A=file\nOD_TEST_B='two'\n", encoding="utf-8")
    load_env(tmp_path / ".env")
    import os
    assert (os.environ["OD_TEST_A"], os.environ.pop("OD_TEST_B")) == ("real", "two")


# --- HTTPS ---
SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()


def signed(client: TestClient, body: dict[str, Any], message_id: str, *, age: int = 0, secret: str = SECRET) -> Any:
    raw, stamp = json.dumps(body).encode(), str(int(time.time()) - age)
    return client.post("/mcp", content=raw, headers={
        "webhook-id": message_id, "webhook-timestamp": stamp, "webhook-signature": sign(secret, message_id, stamp, raw)})


def rpc(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}


def test_https_checks_signature_age_and_repeats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app(repo_root=REPO_ROOT, data_dir=tmp_path / "srv"))
    monkeypatch.delenv("SIMHOURS_SIGNING_SECRET", raising=False)
    assert client.post("/mcp", json=rpc("describe", {})).status_code == 503
    monkeypatch.setenv("SIMHOURS_SIGNING_SECRET", SECRET)
    assert client.post("/mcp", json=rpc("describe", {})).status_code == 401
    assert signed(client, rpc("describe", {}), "w1", age=3600).status_code == 401
    assert signed(client, rpc("describe", {}), "w1", secret="whsec_" + base64.b64encode(b"x" * 32).decode()).status_code == 401
    names = signed(client, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, "w2").json()["result"]["tools"]
    assert [t["name"] for t in names] == ["describe", "start_session", "deliver", "status", "stop"]
    assert signed(client, rpc("describe", {}), "w3").json()["result"]["structuredContent"]["contract"] == "operator"
    first = signed(client, rpc("start_session", start_args(url="http://not-real.test")), "w4").json()
    assert first["result"]["structuredContent"]["accepted"] is True
    # Same webhook-id with another body: the first answer again, and nothing new happens.
    assert signed(client, rpc("stop", {"stop_id": "s"}), "w4").json() == first
    assert signed(client, rpc("status", {}), "w5").json()["result"]["structuredContent"]["state"] == "idle"
    assert signed(client, rpc("deliver", {}), "w6").json()["result"]["isError"] is True
