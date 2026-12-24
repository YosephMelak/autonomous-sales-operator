"""Relay transport: this program connects out to Sim Hours, so no public address is needed.

Run with: python -m operator_desk.simhours.relay
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from operator_desk.simhours.front_door import FrontDoor
from operator_desk.simhours.llm import OpenRouter
from operator_desk.simhours.market_agent import MarketAgent
from operator_desk.simhours.mcp_client import McpClient, McpError

DEFAULT_RELAY_URL = "https://simhours.10academy.org/api/mcp/relay"
WAIT_S = 20
MAX_REPLY_BYTES = 64 * 1024


def read_call(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Find the tool name and arguments. The guide does not show this item, so known shapes are tried."""
    call: Any = item.get("payload") or item.get("body") or item.get("request") or item
    if isinstance(call, str):
        call = json.loads(call)
    if call.get("method") == "tools/call":
        call = call.get("params") or {}
    name = call.get("tool") or call.get("name") or item.get("tool") or item.get("name")
    if not name and item.get("kind") in {"health", "probe"}:
        return "describe", {}
    for source in (call, item):
        for field in ("args", "arguments", "input"):
            if isinstance(source.get(field), dict):
                return str(name), source[field]
    # A payload that holds the arguments themselves, with the tool named beside it.
    return str(name), call if call is not item else {}


class RelayWorker:
    def __init__(self, door: FrontDoor, client: McpClient, *, pollers: int = 2, wait_s: int = WAIT_S) -> None:
        self.door = door
        self.client = client
        self.pollers = pollers
        self.wait_s = wait_s
        self.fatal: str | None = None
        self._stop = threading.Event()
        # Wide enough that status and stop are answered while events are still being worked on.
        self._pool = ThreadPoolExecutor(max_workers=12)
        self._seen: set[str] = set()
        self._seen_lock = threading.Lock()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        threads = [threading.Thread(target=self._poll, daemon=True) for _ in range(self.pollers)]
        for t in threads:
            t.start()
        while any(t.is_alive() for t in threads):
            for t in threads:
                t.join(0.2)
        self._pool.shutdown(wait=True)

    def _poll(self) -> None:
        wait = 0.5
        while not self._stop.is_set():
            try:
                answer = self.client.call("endpoint_inbox_next", {"wait_s": self.wait_s}, timeout=self.wait_s + 15)
                wait = 0.5
            except McpError as exc:
                if exc.status in {401, 403}:
                    self.fatal = "Sim Hours refused the relay key. Check SIMHOURS_RELAY_KEY."
                    self._stop.set()
                    return
                print(f"[relay] {exc}; trying again in {wait:.1f}s", flush=True)
                self._stop.wait(wait)
                wait = min(wait * 2, 10.0)
                continue
            except (httpx.HTTPError, ValueError) as exc:
                print(f"[relay] {type(exc).__name__}; trying again in {wait:.1f}s", flush=True)
                self._stop.wait(wait)
                wait = min(wait * 2, 10.0)
                continue
            item = answer.get("item") if isinstance(answer, dict) else None
            if not isinstance(item, dict) or not item.get("message_id"):
                continue
            message_id = str(item["message_id"])
            with self._seen_lock:
                if message_id in self._seen:  # offered again while the first is still being handled
                    continue
                self._seen.add(message_id)
            self._pool.submit(self._handle, message_id, item)

    def _handle(self, message_id: str, item: dict[str, Any]) -> None:
        started = time.monotonic()
        tool = "?"
        try:
            self._send("endpoint_inbox_ack", {"message_id": message_id})
            try:
                if item.get("kind") == "webhook":
                    raise ValueError("Operator contract v1 has no webhooks; events arrive through deliver.")
                tool, args = read_call(item)
                output = self.door.call(tool, args)
                if len(json.dumps(output).encode()) > MAX_REPLY_BYTES:
                    raise ValueError("The answer is too large for the relay.")
                reply: dict[str, Any] = {"output": output}
            except Exception as exc:
                print(f"[relay] {tool} failed: {type(exc).__name__}: {exc}", flush=True)
                reply = {"error": {"code": "tool_error", "message": str(exc)[:500]}}
            result = self._send("endpoint_reply", {"message_id": message_id, **reply})
            print(f"[relay] {item.get('kind')} {tool}: {result.get('status')} in {time.monotonic() - started:.1f}s", flush=True)
        except Exception as exc:
            print(f"[relay] could not answer {tool}: {type(exc).__name__}: {exc}", flush=True)
            with self._seen_lock:
                self._seen.discard(message_id)  # so that a new offer is answered, from the stored first answer

    def _send(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Ack and reply are safe to repeat: the relay answers 'duplicate'."""
        for attempt in range(3):
            try:
                return self.client.call(name, args, timeout=10)
            except (McpError, httpx.HTTPError):
                if attempt == 2:
                    raise
                time.sleep(0.3 * (attempt + 1))
        raise AssertionError("unreachable")


def load_env(path: Path) -> None:
    """Read KEY=VALUE lines. Values already set in the environment win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and name and not name.startswith("#"):
            os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


def main() -> int:
    root = Path(os.environ.get("OPERATOR_REPO_ROOT", ".")).resolve()
    load_env(root / ".env")
    key = os.environ.get("SIMHOURS_RELAY_KEY", "").strip()
    if not key:
        print("SIMHOURS_RELAY_KEY is missing. Put it in the .env file.")
        return 2
    live = os.environ.get("OPERATOR_LLM_MODE") == "live"
    data = root / "workdir" / "simhours"
    if live:
        try:
            ask = OpenRouter.from_env()
        except ValueError as exc:
            print(f"[relay] {exc}")
            return 2
        agent = MarketAgent(data, ask, max_usd=float(os.environ.get("OPERATOR_MAX_RUN_USD") or 1.0))
        door = FrontDoor(data, handler=agent, models=ask.models)
        door.resume()
    else:
        door = FrontDoor(data)
    worker = RelayWorker(door, McpClient(os.environ.get("SIMHOURS_RELAY_URL") or DEFAULT_RELAY_URL, key))
    print("[relay] connected mode:", door.describe()["capabilities"][0], "- press Ctrl+C to end", flush=True)
    if door.describe()["capabilities"] == ["observe_only"]:
        print("[relay] OBSERVE ONLY: events are recorded, nothing is sold. Do NOT start the graded run.", flush=True)
    try:
        worker.run()
    except KeyboardInterrupt:
        worker.stop()
    if worker.fatal:
        print(f"[relay] {worker.fatal}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
