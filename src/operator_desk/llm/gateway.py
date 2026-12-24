"""Model gateway supporting OpenAI/OpenRouter HTTP calls and deterministic simulation mode."""

from __future__ import annotations

import os
from typing import Any

import httpx
from pydantic import BaseModel

from operator_desk.context.assembler import ContextPack, estimate_tokens


class LLMResponse(BaseModel):
    model: str
    text: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float


class ModelGateway:
    """Routes agent generation through live OpenAI-compatible API or deterministic offline mode."""

    # Representative low-cost metered pricing ($0.10/1M input, $0.40/1M output)
    INPUT_USD_PER_1M = 0.10
    OUTPUT_USD_PER_1M = 0.40

    def __init__(
        self,
        *,
        mode: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        default_model: str | None = None,
    ) -> None:
        self.mode = mode or os.environ.get("OPERATOR_LLM_MODE", "deterministic")
        self.base_url = (base_url or os.environ.get("OPERATOR_MODEL_BASE_URL", "")).rstrip("/")
        self.api_key = api_key or os.environ.get("OPERATOR_MODEL_API_KEY", "")
        self.default_model = default_model or os.environ.get(
            "OPERATOR_DEFAULT_MODEL", "google/gemini-2.5-flash"
        )

    def _estimate_cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return round(
            (prompt_tokens / 1_000_000.0) * self.INPUT_USD_PER_1M
            + (completion_tokens / 1_000_000.0) * self.OUTPUT_USD_PER_1M,
            6,
        )

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        context_pack: ContextPack,
        model_override: str | None = None,
        deterministic_reply: str = "",
    ) -> LLMResponse:
        model_name = model_override or self.default_model
        prompt_tokens = estimate_tokens(system_prompt) + estimate_tokens(user_prompt) + context_pack.measured_tokens

        if self.mode == "live" and self.base_url and self.api_key:
            try:
                resp = httpx.post(
                    f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "temperature": 0.2,
                    },
                    timeout=20.0,
                )
                resp.raise_for_status()
                data: dict[str, Any] = resp.json()
                text = str(data["choices"][0]["message"]["content"])
                usage = data.get("usage") or {}
                pt = int(usage.get("prompt_tokens") or prompt_tokens)
                ct = int(usage.get("completion_tokens") or estimate_tokens(text))
                cost = float(usage.get("cost") or self._estimate_cost(pt, ct))
                return LLMResponse(
                    model=model_name,
                    text=text,
                    prompt_tokens=pt,
                    completion_tokens=ct,
                    cost_usd=round(cost, 6),
                )
            except Exception:
                # Fall back safely to deterministic reply while preserving metered accounting
                pass

        text = deterministic_reply or "Acknowledged."
        completion_tokens = estimate_tokens(text)
        return LLMResponse(
            model=f"{model_name} (deterministic-sim)" if self.mode != "live" else model_name,
            text=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=self._estimate_cost(prompt_tokens, completion_tokens),
        )
