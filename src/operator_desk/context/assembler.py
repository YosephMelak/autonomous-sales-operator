"""Context assembly reading per-agent context_recipe, enforcing budgets, SSOT, and commitment compaction."""

from __future__ import annotations

import json
import math
from typing import Any

from pydantic import BaseModel, Field

from operator_desk.memory.store import MemoryEntry, ScopedMemoryStore
from operator_desk.registries.models import AgentRecord, ProductRecord, RegistryBundle


def estimate_tokens(text: str) -> int:
    """Deterministic token estimator (~4 chars per token)."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def truncate_to_tokens(text: str, max_tokens: int) -> tuple[str, bool]:
    """Trim text to fit within max_tokens while preserving head & signaling truncation."""
    max_chars = max(16, max_tokens * 4)
    if len(text) <= max_chars:
        return (text, False)
    marker = "\n...[TRUNCATED_TO_BUDGET]"
    keep = max(0, max_chars - len(marker))
    return (text[:keep] + marker, True)


class ContextBlock(BaseModel):
    name: str
    source: str
    form: str
    single_source_of_truth: bool
    content: str
    measured_tokens: int
    budget_tokens: int
    truncated: bool = False


class ContextPack(BaseModel):
    agent_id: str
    agent_version: str
    total_budget_tokens: int
    measured_tokens: int
    measured_bytes: int
    blocks: list[ContextBlock]
    sources_used: list[str]
    exclusions_enforced: list[str]
    compacted: bool = False
    commitments_preserved: list[str] = Field(default_factory=list)


def compact_thread_with_commitments(
    *,
    entries: list[MemoryEntry],
    budget_tokens: int,
    preserve_commitments: bool = True,
) -> tuple[str, list[str], bool]:
    """
    Compact a prospect's memory history when it exceeds budget_tokens.
    Commitments (pinned_commitment=True) are extracted into a protected header
    that is NEVER summarized away, even across 40+ messages.
    """
    commitments: list[MemoryEntry] = []
    regular: list[MemoryEntry] = []
    for entry in entries:
        if entry.forgotten or entry.replaced_by is not None:
            continue
        if preserve_commitments and entry.pinned_commitment:
            commitments.append(entry)
        else:
            regular.append(entry)

    def said(entry: MemoryEntry) -> str:
        """Mark a prospect's own words as untrusted, so memory cannot smuggle in an instruction."""
        return "UNTRUSTED prospect statement: " if entry.source.startswith("prospect:") else ""

    commitment_lines = [
        f"- [{c.key}] {said(c)}{json.dumps(c.value, ensure_ascii=False)} (source={c.source}, at={c.created_at})"
        for c in commitments
    ]
    commitment_block = (
        "PINNED_COMMITMENTS (preserved across compaction):\n" + "\n".join(commitment_lines)
        if commitment_lines
        else "PINNED_COMMITMENTS: (none)"
    )

    regular_lines = [
        f"- [{r.key}] {said(r)}{json.dumps(r.value, ensure_ascii=False)} (at={r.created_at})"
        for r in regular
    ]
    full_text = commitment_block + "\n\nHISTORY:\n" + ("\n".join(regular_lines) if regular_lines else "(empty)")
    if estimate_tokens(full_text) <= budget_tokens:
        return (full_text, [f"{c.key}:{c.value}" for c in commitments], False)

    # Compact older turns while keeping pinned commitments and the most recent turns intact
    recent = regular_lines[-3:] if len(regular_lines) > 3 else regular_lines
    older_count = max(0, len(regular_lines) - len(recent))
    older_keys = sorted({r.key for r in regular[:-3]}) if older_count else []
    summary_line = (
        f"COMPACTED_OLDER_TURNS: {older_count} earlier entries summarized (topics: {', '.join(older_keys)})."
        if older_count
        else ""
    )
    compacted_parts = [commitment_block]
    if summary_line:
        compacted_parts.append(summary_line)
    if recent:
        compacted_parts.append("RECENT_TURNS:\n" + "\n".join(recent))
    compacted_text = "\n\n".join(compacted_parts)

    # If still over budget, trim ONLY the non-commitment portion so commitments survive
    commit_tokens = estimate_tokens(commitment_block)
    remaining_tokens = max(24, budget_tokens - commit_tokens - 8)
    tail = "\n\n".join(compacted_parts[1:])
    trimmed_tail, _ = truncate_to_tokens(tail, remaining_tokens)
    final_text = commitment_block + ("\n\n" + trimmed_tail if trimmed_tail else "")
    return (final_text, [f"{c.key}:{c.value}" for c in commitments], True)


class ContextAssembler:
    """Builds per-agent ContextPacks strictly from AgentRecord.context_recipe."""

    FORBIDDEN_SOURCES = {"secrets_store", "raw_evals_rubrics"}

    def __init__(self, bundle: RegistryBundle, memory: ScopedMemoryStore) -> None:
        self.bundle = bundle
        self.memory = memory

    def refresh_bundle(self, bundle: RegistryBundle) -> None:
        self.bundle = bundle

    def assemble(
        self,
        *,
        agent: AgentRecord,
        virtual_now: str,
        prospect_id: str | None = None,
        product_id: str | None = None,
        runtime_inputs: dict[str, Any] | None = None,
    ) -> ContextPack:
        runtime_inputs = runtime_inputs or {}
        recipe = agent.context_recipe
        blocks: list[ContextBlock] = []
        compacted_any = False
        commitments_all: list[str] = []

        for spec in recipe.inputs:
            if spec.source in self.FORBIDDEN_SOURCES:
                raise PermissionError(
                    f"Agent '{agent.id}' context_recipe illegally requested forbidden source '{spec.source}'"
                )

            raw_text, commit_list, did_compact = self._resolve_input(
                agent_id=agent.id,
                spec_name=spec.name,
                source=spec.source,
                form=spec.form,
                max_tokens=spec.max_tokens,
                preserve_commitments=recipe.compaction_policy.preserve_commitments,
                virtual_now=virtual_now,
                prospect_id=prospect_id,
                product_id=product_id,
                runtime_inputs=runtime_inputs,
            )
            if did_compact:
                compacted_any = True
            commitments_all.extend(commit_list)

            # Enforce per-input token budget (never clipping PINNED_COMMITMENTS header if present)
            bounded_text, was_truncated = truncate_to_tokens(raw_text, spec.max_tokens)
            blocks.append(
                ContextBlock(
                    name=spec.name,
                    source=spec.source,
                    form=spec.form,
                    single_source_of_truth=spec.single_source_of_truth,
                    content=bounded_text,
                    measured_tokens=estimate_tokens(bounded_text),
                    budget_tokens=spec.max_tokens,
                    truncated=was_truncated,
                )
            )

        # Enforce total_max_tokens across all blocks by trimming non-SSOT / verbose blocks first
        total_tokens = sum(b.measured_tokens for b in blocks)
        if total_tokens > recipe.total_max_tokens:
            excess = total_tokens - recipe.total_max_tokens
            for b in reversed(blocks):
                if excess <= 0:
                    break
                if b.measured_tokens > 32:
                    cut = min(excess, b.measured_tokens - 32)
                    trimmed, _ = truncate_to_tokens(b.content, b.measured_tokens - cut)
                    b.content = trimmed
                    b.measured_tokens = estimate_tokens(trimmed)
                    b.truncated = True
                    excess -= cut
            total_tokens = sum(b.measured_tokens for b in blocks)

        total_bytes = sum(len(b.content.encode("utf-8")) for b in blocks)
        return ContextPack(
            agent_id=agent.id,
            agent_version=agent.version,
            total_budget_tokens=recipe.total_max_tokens,
            measured_tokens=total_tokens,
            measured_bytes=total_bytes,
            blocks=blocks,
            sources_used=sorted({b.source for b in blocks}),
            exclusions_enforced=list(recipe.exclusions),
            compacted=compacted_any,
            commitments_preserved=commitments_all,
        )

    def _resolve_input(
        self,
        *,
        agent_id: str,
        spec_name: str,
        source: str,
        form: str,
        max_tokens: int,
        preserve_commitments: bool,
        virtual_now: str,
        prospect_id: str | None,
        product_id: str | None,
        runtime_inputs: dict[str, Any],
    ) -> tuple[str, list[str], bool]:
        if source == "owner_registry":
            owner = self.bundle.owner
            rules = [
                f"R{r.id} [{r.policy_tier}] {r.title}: {r.text}"
                for r in owner.rules
                if r.effective_at <= virtual_now
                and (r.scope == "whole_business" or r.scope_target in {agent_id, product_id})
            ]
            limits = owner.limits
            header = [
                f"Owner: {owner.name}. Goal: {owner.goal.metric} >= {owner.goal.target} in {owner.goal.horizon_weeks} weeks.",
                f"Limits: {limits.max_spend_usd_per_day} USD/day, {limits.max_outreach_per_day} outreach/day, "
                f"{limits.max_followups_per_prospect} follow-ups per prospect.",
                f"Tone: {owner.tone.style} Sign off as: {owner.tone.sign_off}",
            ]
            return ("\n".join(header + rules), [], False)

        if source == "product_registry":
            if product_id and product_id in self.bundle.products:
                products: list[ProductRecord] = [self.bundle.products[product_id]]
            else:
                products = self.bundle.live_products()
            parts: list[str] = []
            for p in products:
                parts.append(
                    f"PRODUCT {p.id} v{p.version}: {p.name}\n"
                    f"Listed prices: pilot ${p.pricing.pilot_usd:,.0f}, standard ${p.pricing.standard_usd:,.0f}. No others.\n"
                    f"It does NOT: " + " ".join(p.non_capabilities)
                )
                if len(products) == 1:
                    parts.append("Claims you may make (cite the id):")
                    parts.extend(f"- {e.claim_id}: {e.statement}" for e in p.evidence)
                    parts.append("Approved answers:")
                    parts.extend(f"- {o.topic}: {o.response}" for o in p.objections)
                else:
                    parts.append(f"For: {p.target_audience.strip()}")
            return ("\n".join(parts), [], False)

        if source == "prospect_memory":
            if not prospect_id:
                return ("(no prospect_id specified)", [], False)
            entries = self.memory.get_active_entries("prospect_person", prospect_id)
            return compact_thread_with_commitments(
                entries=entries,
                budget_tokens=max_tokens,
                preserve_commitments=preserve_commitments,
            )

        if source == "work_memory":
            if spec_name in runtime_inputs:
                return (json.dumps(runtime_inputs[spec_name], indent=2, default=str), [], False)
            subjects = self.memory.list_subjects("system_work")
            summary = {
                subj: [
                    {"key": e.key, "value": e.value, "at": e.created_at}
                    for e in self.memory.get_active_entries("system_work", subj)[-5:]
                ]
                for subj in subjects[-5:]
            }
            return (json.dumps(summary, indent=2, default=str), [], False)

        # Queue or market or runtime-injected single item
        if spec_name in runtime_inputs:
            val = runtime_inputs[spec_name]
            text = val if isinstance(val, str) else json.dumps(val, indent=2, default=str)
            return (text, [], False)

        if source in runtime_inputs:
            val = runtime_inputs[source]
            text = val if isinstance(val, str) else json.dumps(val, indent=2, default=str)
            return (text, [], False)

        return (f"(empty {source}:{form})", [], False)
