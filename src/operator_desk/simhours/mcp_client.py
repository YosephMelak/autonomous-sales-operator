"""Small MCP client over Streamable HTTP, used for the relay and for the market world.

The HTTP details (IPv4 only, SSE bodies, session header) follow the author's Week 2 relay client,
which ran against the real Sim Hours service.
"""

from __future__ import annotations

import json
import threading
import uuid
from typing import Any

import httpx


class McpError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, body: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def _parse(resp: httpx.Response) -> dict[str, Any]:
    if "text/event-stream" not in resp.headers.get("content-type", "").lower():
        return resp.json()
    found: dict[str, Any] | None = None
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            try:
                data = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and ("result" in data or "error" in data):
                found = data
    if found is None:
        raise McpError("The server sent an empty event stream.")
    return found


class McpClient:
    """Thread-safe. It never retries by itself: only the caller knows if repeating a call is safe."""

    def __init__(self, url: str, token: str, *, timeout: float = 30.0, transport: httpx.BaseTransport | None = None) -> None:
        self.url = url
        self._token = token
        self._session: str | None = None
        self._ready = False
        self._lock = threading.Lock()
        if transport is None and url.startswith("https://"):
            transport = httpx.HTTPTransport(local_address="0.0.0.0", retries=2)  # retries connecting only
        self._http = httpx.Client(timeout=httpx.Timeout(timeout, connect=8.0), transport=transport)

    def close(self) -> None:
        self._http.close()

    def _post(self, method: str, params: dict[str, Any], *, notify: bool = False, timeout: float | None = None) -> Any:
        headers = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {self._token}"}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            body["id"] = str(uuid.uuid4())
        extra = {} if timeout is None else {"timeout": httpx.Timeout(timeout, connect=8.0)}
        resp = self._http.post(self.url, json=body, headers=headers, **extra)
        if resp.status_code >= 400:
            if resp.status_code == 404:
                self._ready, self._session = False, None  # the server forgot this session
            raise McpError(f"HTTP {resp.status_code} on {method}: {resp.text[:300]}", status=resp.status_code)
        self._session = resp.headers.get("mcp-session-id") or self._session
        if notify or not resp.content.strip():
            return {}
        data = _parse(resp)
        if data.get("error"):
            raise McpError(f"{method} failed: {str(data['error'])[:300]}", body=data["error"])
        return data.get("result") or {}

    def _connect(self) -> None:
        with self._lock:
            if self._ready:
                return
            self._post("initialize", {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "operator-desk", "version": "0.1.0"},
            })
            self._post("notifications/initialized", {}, notify=True)
            self._ready = True

    def list_tools(self) -> list[dict[str, Any]]:
        self._connect()
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):
            page = self._post("tools/list", {"cursor": cursor} if cursor else {})
            tools += page.get("tools") or []
            cursor = page.get("nextCursor")
            if not cursor:
                break
        return tools

    def call(self, name: str, arguments: dict[str, Any], *, timeout: float | None = None) -> Any:
        self._connect()
        result = self._post("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        content = result.get("content") or []
        text = content[0].get("text") if content and isinstance(content[0], dict) else None
        value = result.get("structuredContent")
        if value is None and text is not None:
            try:
                value = json.loads(text)
            except json.JSONDecodeError:
                value = {"text": text}
        if result.get("isError"):
            raise McpError(f"Tool {name} returned an error: {str(value)[:300]}", body=value)
        return value if value is not None else {}
