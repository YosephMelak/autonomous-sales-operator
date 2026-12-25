"""Model calls for the market agent, with a hard time limit and a second model as backup."""

from __future__ import annotations

import copy
import json
import os
import time
from collections.abc import Callable
from typing import Any

import httpx
from pydantic import BaseModel

from operator_desk.llm.gateway import parse_json_object


MAX_TOKENS = 5000
# The same model runs at many providers. The fastest one below this price (dollars per million tokens) answers about
# twice as fast as the default choice. The ceiling is needed: some fast providers cost ten times more.
FASTEST = {"sort": "throughput", "max_price": {"prompt": 0.16, "completion": 0.61}}


class ModelDown(RuntimeError):
    """No model gave a usable answer in time. The failed tries still cost money."""

    def __init__(self, message: str, cost_usd: float = 0.0) -> None:
        super().__init__(message)
        self.cost_usd = cost_usd


class Answer(BaseModel):
    data: dict[str, Any]
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0


# (system, user, seconds allowed) -> Answer
Ask = Callable[[str, str, float], Answer]


class OpenRouter:
    def __init__(self, base_url: str, key: str, models: list[str]) -> None:
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.models = models
        self._http = httpx.Client(headers={"Authorization": f"Bearer {key}"}, timeout=httpx.Timeout(15.0, connect=6.0))

    @classmethod
    def from_env(cls) -> OpenRouter:
        first = os.environ.get("OPERATOR_DEFAULT_MODEL", "").strip()
        base, key = os.environ.get("OPERATOR_MODEL_BASE_URL", ""), os.environ.get("OPERATOR_MODEL_API_KEY", "")
        if not (first and base and key):
            raise ValueError("Set OPERATOR_DEFAULT_MODEL, OPERATOR_MODEL_BASE_URL and OPERATOR_MODEL_API_KEY in .env.")
        backup = os.environ.get("OPERATOR_BACKUP_MODEL", "").strip()
        return cls(base, key, [m for m in (first, backup) if m])

    @property
    def backup(self) -> OpenRouter:
        """The same service with the backup model first, for an answer that was readable but not usable."""
        other = copy.copy(self)
        other.models = self.models[::-1]
        return other

    def __call__(self, system: str, user: str, seconds: float) -> Answer:
        end = time.monotonic() + seconds
        spent, errors = 0.0, []
        slow: set[str] = set()
        max_tokens, note = MAX_TOKENS, ""  # a bad answer changes the next try, because the same question can fail the same way
        for turn, model in enumerate([self.models[0], *self.models, *self.models[1:]]):  # the first model twice, then the backup; the backup again if its answer was unreadable
            left = end - time.monotonic()
            if left < 2:
                break
            if model in slow:  # a second slow try would use up the backup's time
                continue
            if model != self.models[-1]:
                left *= 0.6
            started = time.monotonic()
            try:
                data = self._post(model, system, user + note, min(left, 25.0), max_tokens, **({"fastest": True} if turn == 0 and "openrouter" in self.url else {}))
            except (httpx.HTTPError, ValueError, TimeoutError) as exc:
                if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                    slow.add(model)
                errors.append(f"{model}: {type(exc).__name__} {str(exc)[:80]}")
                continue
            usage = data.get("usage") or {}
            spent += float(usage.get("cost") or 0.0)
            choices = data.get("choices") or [{}]
            finish = str(choices[0].get("finish_reason") or "stop")
            if finish != "stop":  # it arrives as a success, and only this field shows that it is not a whole answer
                errors.append(f"{model}: answer ended with {finish!r}")
                if finish == "length":
                    max_tokens = 2 * MAX_TOKENS
                    note = "\n\nYour last answer was cut off because it was too long. Think briefly and answer shorter, with the whole JSON object."
                continue
            parsed = parse_json_object(str((choices[0].get("message") or {}).get("content") or ""))
            if parsed is None:
                errors.append(f"{model}: no JSON object")
                note = "\n\nYour last answer was not one valid JSON object. Answer with the JSON object only."
                continue
            return Answer(
                data=parsed, model=model, prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0), cost_usd=spent,
                seconds=round(time.monotonic() - started, 2),
            )
        raise ModelDown("; ".join(errors) or "no time left", spent)

    def _post(self, model: str, system: str, user: str, seconds: float, max_tokens: int = MAX_TOKENS, fastest: bool = False) -> dict[str, Any]:
        """Streams the body so that a slow, dripping answer cannot pass the time limit."""
        end = time.monotonic() + seconds
        body = {
            "model": model, "temperature": 0.2, "max_tokens": max_tokens, "reasoning": {"effort": "low"}, "usage": {"include": True},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        if fastest:
            body["provider"] = FASTEST
        with self._http.stream("POST", self.url, json=body) as resp:
            if resp.status_code != 200:
                raise ValueError(f"HTTP {resp.status_code}")
            chunks = []
            for chunk in resp.iter_bytes():
                chunks.append(chunk)
                if time.monotonic() > end:
                    raise TimeoutError("model too slow")
        return json.loads(b"".join(chunks))
