"""Pydantic-enforced registry schemas for Owner, Products, and Agents."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

PolicyTier = Literal["act", "act_and_tell_owner", "wait_for_owner_approval", "never"]
RuleScope = Literal["whole_business", "one_product", "one_agent"]
MemoryScope = Literal["prospect_person", "system_work", "business"]
ProductStatus = Literal["draft", "live", "paused", "retired"]


class OwnerContact(BaseModel):
    email: str
    console_channel: str


class SystemIdentity(BaseModel):
    agent_system_name: str
    sender_identity: str
    test_mode_only: bool

    @field_validator("test_mode_only")
    @classmethod
    def must_be_test_mode(cls, v: bool) -> bool:
        if not v:
            raise ValueError("test_mode_only must be true; live real-world outreach is forbidden.")
        return v


class OwnerGoal(BaseModel):
    metric: str
    target: int = Field(ge=1)
    horizon_weeks: int = Field(ge=1)
    secondary_metric: str
    secondary_target: int = Field(ge=0)
    at_risk_pace_ratio: float = Field(gt=0.0, le=1.0)


class OwnerLimits(BaseModel):
    max_spend_usd_per_day: float = Field(gt=0.0)
    max_outreach_per_day: int = Field(ge=1)
    max_followups_per_prospect: int = Field(ge=1)
    max_discount_pct_without_approval: float = Field(ge=0.0, le=0.0)
    max_registry_changes_per_day: int = Field(ge=1)


class OwnerApprovals(BaseModel):
    batch_schedule: str
    required_for: list[str] = Field(min_length=1)


class OwnerTone(BaseModel):
    style: str
    sign_off: str


class OwnerRule(BaseModel):
    id: int = Field(ge=1)
    title: str = Field(min_length=1)
    owner: str = Field(min_length=1)
    scope: RuleScope
    scope_target: str = Field(min_length=1)
    effective_at: str = Field(min_length=1)
    policy_tier: PolicyTier
    text: str = Field(min_length=1)


class OwnerRecord(BaseModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    contact: OwnerContact
    system_identity: SystemIdentity
    goal: OwnerGoal
    limits: OwnerLimits
    approvals: OwnerApprovals
    tone: OwnerTone
    rules: list[OwnerRule] = Field(min_length=10)

    @model_validator(mode="after")
    def check_rule_ids_unique(self) -> "OwnerRecord":
        ids = [r.id for r in self.rules]
        if len(ids) != len(set(ids)):
            raise ValueError("Owner rule IDs must be unique.")
        return self


class ProductPricing(BaseModel):
    standard_usd: float = Field(gt=0.0)
    pilot_usd: float = Field(gt=0.0)
    currency: str = "USD"
    discount_policy: str = Field(min_length=1)


class EvidenceItem(BaseModel):
    claim_id: str = Field(min_length=1)
    statement: str = Field(min_length=1)
    file_path: str = Field(min_length=1)
    source_repo_ref: str = Field(min_length=1)
    measured_at: str = Field(min_length=1)


class DeliveryChannel(BaseModel):
    channel_type: Literal["factory_contract_v1", "audit_contract_v1"]
    service_name: str = Field(min_length=1)
    endpoint_env_var: str = Field(min_length=1)
    tools: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def must_have_order_tools(self) -> "DeliveryChannel":
        required = {"submit_order", "order_status"}
        missing = required - set(self.tools)
        if missing:
            raise ValueError(f"delivery_channel.tools missing required tools: {sorted(missing)}")
        return self


class ProductCapacity(BaseModel):
    max_concurrent_pilots: int = Field(ge=1)
    typical_lead_days: int = Field(ge=1)


class ProductObjection(BaseModel):
    topic: str = Field(min_length=1)
    response: str = Field(min_length=1)
    evidence_claim_ids: list[str] = Field(min_length=1)


class ProductRecord(BaseModel):
    id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    status: ProductStatus
    owner: str = Field(min_length=1)
    name: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    target_audience: str = Field(min_length=1)
    match_keywords: list[str] = Field(default_factory=list)
    deliverables: list[str] = Field(min_length=1)
    pricing: ProductPricing
    evidence: list[EvidenceItem] = Field(min_length=1)
    non_capabilities: list[str] = Field(min_length=1)
    delivery_channel: DeliveryChannel
    capacity: ProductCapacity
    objections: list[ProductObjection] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_objection_evidence_links(self) -> "ProductRecord":
        known_ids = {ev.claim_id for ev in self.evidence}
        for obj in self.objections:
            unknown = set(obj.evidence_claim_ids) - known_ids
            if unknown:
                raise ValueError(
                    f"Objection '{obj.topic}' references unknown claim_ids: {sorted(unknown)}"
                )
        return self

    def verify_evidence_files(self, repo_root: Path) -> None:
        for ev in self.evidence:
            candidate = (repo_root / ev.file_path).resolve()
            if not candidate.is_relative_to(repo_root.resolve()):
                raise ValueError(f"Evidence path escapes repo_root: {ev.file_path}")
            if not candidate.is_file():
                raise FileNotFoundError(
                    f"Product '{self.id}' claim '{ev.claim_id}' cites missing file: {ev.file_path}"
                )


class ContextInputSpec(BaseModel):
    name: str = Field(min_length=1)
    source: str = Field(min_length=1)
    form: str = Field(min_length=1)
    max_tokens: int = Field(gt=0)
    single_source_of_truth: bool


class ContextWriteBackSpec(BaseModel):
    scope: MemoryScope
    target: str = Field(min_length=1)
    fields: list[str] = Field(min_length=1)


class CompactionPolicy(BaseModel):
    enabled: bool
    preserve_commitments: bool
    trigger_ratio: float = Field(ge=0.5, le=0.95)


class ContextRecipe(BaseModel):
    inputs: list[ContextInputSpec] = Field(min_length=1)
    total_max_tokens: int = Field(gt=0)
    write_backs: list[ContextWriteBackSpec] = Field(min_length=1)
    exclusions: list[str] = Field(min_length=1)
    compaction_policy: CompactionPolicy


class ModelBudget(BaseModel):
    model: str = Field(min_length=1)
    max_tokens_per_step: int = Field(gt=0)
    max_cost_usd_per_day: float = Field(gt=0.0)
    max_turns_per_run: int = Field(ge=1)


class MemoryScopesConfig(BaseModel):
    read: list[MemoryScope] = Field(min_length=1)
    write: list[MemoryScope] = Field(min_length=1)


class AgentRecord(BaseModel):
    id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    kind: Literal["lead", "specialist"]
    owner: str = Field(min_length=1)
    role: str = Field(min_length=1)
    goal: str = Field(min_length=1)
    instructions: str = Field(min_length=1)
    model_budget: ModelBudget
    tools: list[str] = Field(min_length=1)
    allowed_policy_tiers: list[PolicyTier] = Field(min_length=1)
    memory_scopes: MemoryScopesConfig
    triggers: list[str] = Field(min_length=1)
    context_recipe: ContextRecipe


class RegistryBundle(BaseModel):
    owner: OwnerRecord
    products: dict[str, ProductRecord]
    agents: dict[str, AgentRecord]

    def live_products(self) -> list[ProductRecord]:
        return [p for p in self.products.values() if p.status == "live"]
