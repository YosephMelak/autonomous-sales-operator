"""Operator contract v1: describe, start_session, deliver, status and stop."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from operator_desk.simhours.mcp_client import McpClient
from operator_desk.simhours.store import ContractStore
from operator_desk.simhours.world import RunStopped, World, is_reachable, is_read_only

# (event, session input, world) -> (status, summary). `world` is None if its address is not real.
Handler = Callable[[dict[str, Any], dict[str, Any], World | None], tuple[str, str]]

STATUSES = {"handled", "deferred", "ignored", "accepted"}
REPEAT_WAIT_S = 45.0  # a repeat waits for the first answer, inside the 60 s limit
STOP_WAIT_S = 10.0  # the contract allows 15 s


def _schema(required: dict[str, str], optional: dict[str, str] | None = None) -> dict[str, Any]:
    fields = {**required, **(optional or {})}
    return {"type": "object", "properties": {k: {"type": t} for k, t in fields.items()}, "required": list(required)}


TOOLS: list[dict[str, Any]] = [
    {"name": "describe", "description": "Health check.", "inputSchema": _schema({})},
    {"name": "start_session", "description": "Open a run with the owner's brief, goal and world access.",
     "inputSchema": _schema(
         {"run_id": "string", "world": "object", "virtual_now": "string"},
         {"client_name": "string", "brief": "string", "goal": "object", "owner_brief_id": "string",
          "products": "array", "deadline_at": "string"})},
    {"name": "deliver", "description": "Handle one event in virtual time, once.",
     "inputSchema": _schema({"event_id": "string", "kind": "string", "virtual_now": "string"}, {"payload": "object"})},
    {"name": "status", "description": "Current state of the agent.", "inputSchema": _schema({})},
    {"name": "stop", "description": "The owner's kill switch. No writes to the world afterwards.",
     "inputSchema": _schema({"stop_id": "string"}, {"reason": "string", "virtual_now": "string"})},
]
# The guide gives types for some fields only by example, so the lenient ones are not enforced.
for _tool in TOOLS:
    for _name in ("brief", "products"):
        if _name in _tool["inputSchema"]["properties"]:
            _tool["inputSchema"]["properties"][_name] = {}


def observe_only(event: dict[str, Any], session: dict[str, Any], world: World | None) -> tuple[str, str]:
    """Used until the market agent is connected: the event is recorded and nothing is done about it."""
    return "deferred", f"Recorded {event.get('kind')}; no market agent is connected, so no action was taken."


class _NotAnswered(Exception):
    pass


START_WAIT_S = 42.0


def _envelopes(value: Any, depth: int = 0) -> list[dict[str, Any]]:
    """Every object inside a webhook item, also one that is packed as JSON text."""
    if isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    if depth > 5 or not isinstance(value, (dict, list)):
        return []
    inner = value.values() if isinstance(value, dict) else value
    return ([value] if isinstance(value, dict) else []) + [d for v in inner for d in _envelopes(v, depth + 1)]


class FrontDoor:
    def __init__(
        self,
        data_dir: Path,
        *,
        handler: Handler | None = None,
        models: list[str] | None = None,
        client_factory: Callable[[str, str], McpClient] = McpClient,
    ) -> None:
        self.data_dir = data_dir
        self.store = ContractStore(data_dir / "contract.db")
        self.store.forget_unfinished()
        self.handler = handler or observe_only
        self.models = models or []
        self._client_factory = client_factory
        self._worlds: dict[str, World] = {}
        self._unreadable: set[str] = set()  # runs whose market gave an error, so start_session does not wait for them
        self._now: dict[str, str] = {}  # the last virtual time per run; webhooks do not carry it
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()

    # --- Entry point shared by the relay and HTTPS ---
    def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool == "describe":
            return self.describe()
        if tool == "status":
            return self.status()
        if tool == "start_session":
            return self._once("", tool, self._key(args, "run_id"), lambda: self._start(args))
        run = self.store.current_session()
        scope = run["run_id"] if run else ""
        if tool == "deliver":
            event_id = self._key(args, "event_id")
            busy = {"event_id": event_id, "status": "accepted", "summary": "Still working on this event."}
            return self._once(scope, tool, event_id, lambda: self._deliver(args, run), busy=busy)
        if tool == "stop":
            return self._once(scope, tool, self._key(args, "stop_id"), lambda: self._stop(args, run))
        raise KeyError(f"Unknown tool: {tool}")

    @staticmethod
    def _key(args: dict[str, Any], name: str) -> str:
        value = args.get(name)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{name} is required")
        return value

    def _once(
        self, scope: str, tool: str, key: str, work: Callable[[], dict[str, Any]], *, busy: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run `work` for the first call with this key; every repeat gets the first answer."""
        give_up = time.monotonic() + (REPEAT_WAIT_S if tool != "stop" else STOP_WAIT_S)
        while not self.store.claim(scope, tool, key):
            known, answer = self.store.lookup(scope, tool, key)
            if answer is not None:
                return answer
            if known and time.monotonic() > give_up:
                if busy is not None:
                    return busy
                raise TimeoutError(f"{tool} {key} is still being worked on")
            time.sleep(0.05)
        try:
            answer = work()
        except BaseException:
            self.store.drop(scope, tool, key)  # not answered, so a retry may do it again
            raise
        self.store.finish(scope, tool, key, answer)
        return answer

    def webhook(self, item: dict[str, Any]) -> dict[str, Any]:
        """Decisions come as webhooks, also over the relay (seen in practice run 3), and are sent again until we answer.

        Only decisions are acted on: other news comes through `deliver` with its own event id, so acting here too would do it twice.
        """
        envelope = next((d for d in _envelopes(item) if isinstance(d.get("type"), str) and isinstance(d.get("data"), dict)), None)
        run = self.store.current_session()
        if run is None or envelope is None or item.get("run_id") not in (None, run["run_id"]):
            print(f"[relay] webhook not used; its fields: {sorted(item)}", flush=True)
            return {"received": True}
        ids = [d[k] for d in _envelopes(item) for k in ("webhook_id", "webhook-id", "event_id") if isinstance(d.get(k), str)]
        event_id = (ids or [str(item.get("message_id"))])[0]
        event = {"event_id": event_id, "kind": envelope["type"], "payload": envelope["data"], "virtual_now": self._now.get(run["run_id"]) or run["input"].get("virtual_now", "")}
        self._record(run["run_id"], "webhook", event)
        if event["kind"] == "approval.decided":
            threading.Thread(target=self.call, args=("deliver", event), daemon=True).start()  # answered at once; the work goes on
        return {"received": True}

    def once_per_message(self, message_id: str, work: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """HTTPS only: a repeated webhook-id gets the first answer. Failed calls may be tried again."""
        failed: dict[str, Any] = {}

        def checked() -> dict[str, Any]:
            answer = work()
            if (answer.get("result") or {}).get("isError"):
                failed.update(answer)
                raise _NotAnswered
            return answer

        try:
            return self._once("", "webhook", message_id, checked)
        except _NotAnswered:
            return failed

    # --- The five tools ---
    def describe(self) -> dict[str, Any]:
        mode = "observe_only" if self.handler is observe_only else "market_agent"
        return {
            "contract": "operator", "contract_version": "1", "name": "operator-desk", "version": "0.1.0",
            "models": self.models, "capabilities": [mode],
        }

    def _start(self, args: dict[str, Any]) -> dict[str, Any]:
        run_id, access = args["run_id"], args.get("world")
        if not isinstance(access, dict) or not access.get("mcp_url") or not access.get("operator_token"):
            return {"accepted": False, "message": "world.mcp_url and world.operator_token are required."}
        self._record(run_id, "start_session", {**args, "world": {k: v if k in {"mcp_url", "expires_at"} else "[HIDDEN]" for k, v in access.items()}})
        self.store.open_session(run_id, args)
        if is_reachable(access["mcp_url"]):
            threading.Thread(target=self._learn_tools, args=(run_id,), daemon=True).start()
            # The market's clock stands still until we answer, so the owner is read and asked first. The limit is 60 s.
            ready, end = getattr(self.handler, "ready", None), time.monotonic() + START_WAIT_S
            while ready is not None and not ready(run_id) and time.monotonic() < end and run_id not in self._unreadable:
                time.sleep(0.1)
        return {"accepted": True, "message": "Session opened."}

    def _deliver(self, args: dict[str, Any], run: dict[str, Any] | None) -> dict[str, Any]:
        event_id = args["event_id"]
        self._record(run["run_id"] if run else "no-session", "deliver", args)
        if run is None:
            return {"event_id": event_id, "status": "ignored", "summary": "No session is open."}
        self._now[run["run_id"]] = str(args.get("virtual_now") or "")
        if self._stopped(run["run_id"]):
            return {"event_id": event_id, "status": "ignored", "summary": "The run is stopped; nothing was done."}
        try:
            status, summary = self.handler(args, run["input"], self.world(run["run_id"]))
        except RunStopped as exc:
            status, summary = "ignored", str(exc)
        if status not in STATUSES:
            raise ValueError(f"The handler returned an unknown status: {status}")
        return {"event_id": event_id, "status": status, "summary": summary[:2000]}

    def status(self) -> dict[str, Any]:
        run = self.store.current_session()
        if run is None:
            return {"state": "idle", "in_flight": []}
        working = self.store.unfinished(run["run_id"], "deliver")
        state = "stopped" if self._stopped(run["run_id"]) else "working" if working else "idle"
        return {"state": state, "in_flight": working}

    def _stop(self, args: dict[str, Any], run: dict[str, Any] | None) -> dict[str, Any]:
        if run is None:
            return {"stopped": True, "open_actions": 0}
        self.store.mark_stopped(run["run_id"])  # first, so no new write can start
        with self._lock:
            world = self._worlds.get(run["run_id"])
        quiet = world.wait_for_writes(STOP_WAIT_S) if world else True
        self._record(run["run_id"], "stop", args)
        return {"stopped": True, "open_actions": 0 if quiet else 1}

    def resume(self) -> None:
        """After a restart: go on with the open run, if there is one."""
        run = self.store.current_session()
        if run is not None and not run["stopped"] and is_reachable(run["input"]["world"]["mcp_url"]):
            threading.Thread(target=self._learn_tools, args=(run["run_id"],), daemon=True).start()

    # --- World ---
    def _stopped(self, run_id: str) -> bool:
        run = self.store.current_session()
        # A session replaced by a newer one may not write either.
        return run is None or run["run_id"] != run_id or run["stopped"]

    def world(self, run_id: str) -> World | None:
        run = self.store.current_session()
        if run is None or run["run_id"] != run_id or not is_reachable(run["input"]["world"]["mcp_url"]):
            return None
        with self._lock:
            if run_id not in self._worlds:
                access = run["input"]["world"]
                client = self._client_factory(access["mcp_url"], access["operator_token"])
                self._worlds[run_id] = World(client, lambda: self._stopped(run_id))
            return self._worlds[run_id]

    def _learn_tools(self, run_id: str) -> None:
        """Save the world's tool list, and its public view, so the market agent can be built from facts."""
        try:
            world = self.world(run_id)
            if world is None:
                return
            run = self.store.current_session()
            if run is not None and hasattr(self.handler, "open"):
                self.handler.open(run["input"], world)
            tools = world.list_tools()
            self._record(run_id, "world_tools", {"tools": tools})
            print(f"[world] {len(tools)} tools: " + ", ".join(
                f"{t.get('name')}{'' if is_read_only(str(t.get('name'))) else '*'}" for t in tools) + "  (* = write)", flush=True)
            if any(t.get("name") == "view" for t in tools):
                self._record(run_id, "world_view", {"view": world.call("view", {})})
        except Exception as exc:  # learning must never break the run
            self._unreadable.add(run_id)
            self._record(run_id, "world_error", {"error": f"{type(exc).__name__}: {exc}"[:500]})
            print(f"[world] could not read the tools: {type(exc).__name__}: {exc}", flush=True)

    def _record(self, run_id: str, what: str, data: dict[str, Any]) -> None:
        folder = self.data_dir / "recordings"
        name = "".join(c if c.isalnum() or c in "-_" else "_" for c in run_id)[:80]
        line = json.dumps({"at": time.time(), "what": what, "data": data}, ensure_ascii=False)
        with self._log_lock:
            folder.mkdir(parents=True, exist_ok=True)
            with (folder / f"{name}.jsonl").open("a", encoding="utf-8") as f:
                f.write(line + "\n")
