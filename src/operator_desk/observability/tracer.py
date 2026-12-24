"""Structured JSONL step tracer for every agent decision, context measurement, model cost, and action."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from operator_desk.context.assembler import ContextPack
from operator_desk.registries.models import PolicyTier


class TraceRecord(BaseModel):
    trace_id: str
    run_id: str
    virtual_now: str
    trigger: str
    agent_id: str
    prospect_id: str | None = None
    product_id: str | None = None
    context_tokens: int
    context_budget_tokens: int
    context_bytes: int
    context_sources: list[str]
    compacted: bool = False
    commitments_preserved: list[str] = Field(default_factory=list)
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    action: str
    policy_tier: PolicyTier
    allowed_now: bool
    reason: str
    evidence_files: list[str] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)


class StepTracer:
    """Appends immutable JSONL step traces for auditability and eval generation."""

    def __init__(self, trace_file: Path, run_id: str) -> None:
        self.trace_file = trace_file
        self.run_id = run_id
        self.trace_file.parent.mkdir(parents=True, exist_ok=True)
        self._records: list[TraceRecord] = []

    def record(
        self,
        *,
        virtual_now: str,
        trigger: str,
        agent_id: str,
        context_pack: ContextPack,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        action: str,
        policy_tier: PolicyTier,
        allowed_now: bool,
        reason: str,
        prospect_id: str | None = None,
        product_id: str | None = None,
        evidence_files: list[str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> TraceRecord:
        rec = TraceRecord(
            trace_id=f"tr-{uuid.uuid4().hex[:12]}",
            run_id=self.run_id,
            virtual_now=virtual_now,
            trigger=trigger,
            agent_id=agent_id,
            prospect_id=prospect_id,
            product_id=product_id,
            context_tokens=context_pack.measured_tokens,
            context_budget_tokens=context_pack.total_budget_tokens,
            context_bytes=context_pack.measured_bytes,
            context_sources=context_pack.sources_used,
            compacted=context_pack.compacted,
            commitments_preserved=context_pack.commitments_preserved,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=round(cost_usd, 6),
            action=action,
            policy_tier=policy_tier,
            allowed_now=allowed_now,
            reason=reason,
            evidence_files=evidence_files or [],
            extra=extra or {},
        )
        self._records.append(rec)
        with self.trace_file.open("a", encoding="utf-8") as fh:
            fh.write(rec.model_dump_json() + "\n")
        return rec

    @property
    def records(self) -> list[TraceRecord]:
        return list(self._records)
