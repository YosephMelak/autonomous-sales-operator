"""The market world's tools. The stop switch is enforced here, so no agent can write past it."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from operator_desk.simhours.mcp_client import McpClient

_READ_NAME = re.compile(r"(^|_)(view|get|list|search|read|find|inbox|status)(_|$)")
_WRITE_NAME = re.compile(r"(^|_)(set|send|reply|book|create|update|submit|request|post|delete|cancel|mark|add|ask)(_|$)")


class RunStopped(RuntimeError):
    """The owner stopped the run."""


def is_read_only(tool: str) -> bool:
    """By name only. Anything not clearly a read counts as a write."""
    return bool(_READ_NAME.search(tool)) and not _WRITE_NAME.search(tool)


def is_reachable(url: str) -> bool:
    """Check contract sends a made-up address. Only https, or this computer for tests, is ever called."""
    parts = urlparse(url)
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost"})


class World:
    def __init__(self, client: McpClient, is_stopped: Callable[[], bool]) -> None:
        self._client = client
        self._is_stopped = is_stopped
        self._writing = threading.Lock()

    def list_tools(self) -> list[dict[str, Any]]:
        return self._client.list_tools()

    def call(self, tool: str, arguments: dict[str, Any], *, timeout: float = 20.0) -> Any:
        if is_read_only(tool):
            return self._client.call(tool, arguments, timeout=timeout)
        with self._writing:  # checked and sent under one lock, so stop() cannot slip in between
            if self._is_stopped():
                raise RunStopped(f"{tool} was not called: the run is stopped.")
            return self._client.call(tool, arguments, timeout=timeout)

    def wait_for_writes(self, seconds: float) -> bool:
        """After the stop flag is set: True once the last write has finished and no more can start."""
        if not self._writing.acquire(timeout=seconds):
            return False
        self._writing.release()
        return True
