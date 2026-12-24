"""Registry loader, schema validator, and OFFER.md / RULES.md generators."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from operator_desk.registries.models import (
    AgentRecord,
    OwnerRecord,
    ProductRecord,
    RegistryBundle,
)


def _load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected mapping in registry file {path}")
    return data


def load_registries(repo_root: Path, verify_evidence: bool = True) -> RegistryBundle:
    """Load and schema-validate owner, product, and agent registries."""
    entries_dir = repo_root / "registries" / "entries"
    owner_path = entries_dir / "owner.yaml"
    owner = OwnerRecord.model_validate(_load_yaml(owner_path))

    products: dict[str, ProductRecord] = {}
    for p_file in sorted((entries_dir / "products").glob("*.yaml")):
        product = ProductRecord.model_validate(_load_yaml(p_file))
        if verify_evidence:
            product.verify_evidence_files(repo_root)
        products[product.id] = product

    if not products:
        raise ValueError("No products registered in registries/entries/products/")

    agents: dict[str, AgentRecord] = {}
    for a_file in sorted((entries_dir / "agents").glob("*.yaml")):
        agent = AgentRecord.model_validate(_load_yaml(a_file))
        agents[agent.id] = agent

    lead_count = sum(1 for a in agents.values() if a.kind == "lead")
    specialist_count = sum(1 for a in agents.values() if a.kind == "specialist")
    if lead_count < 1 or specialist_count < 3:
        raise ValueError(
            f"Require >= 1 lead agent and >= 3 specialist agents; found {lead_count} lead, {specialist_count} specialist."
        )

    return RegistryBundle(owner=owner, products=products, agents=agents)


def generate_offer_markdown(bundle: RegistryBundle) -> str:
    """Render OFFER.md directly from product registry entries so the two never disagree."""
    lines: list[str] = [
        "# Product Offer & Evidence Catalog",
        "",
        "> Auto-generated from `registries/entries/products/*.yaml`. Do not hand-edit independently of the product registry.",
        "",
        f"**Owner:** {bundle.owner.name} (`{bundle.owner.id}`)  ",
        f"**Currency:** USD (listed prices only; any discount requires written owner approval)",
        "",
    ]
    for product in bundle.products.values():
        lines.extend(
            [
                f"## {product.name} (`{product.id}` · v{product.version} · `{product.status}`)",
                "",
                f"- **Owner:** {product.owner}",
                f"- **For whom:** {product.target_audience.strip()}",
                f"- **Summary:** {product.summary.strip()}",
                f"- **Pricing:** Standard `${product.pricing.standard_usd:,.2f}` {product.pricing.currency} | Pilot `${product.pricing.pilot_usd:,.2f}` {product.pricing.currency}",
                f"- **Discount Policy:** {product.pricing.discount_policy}",
                f"- **Delivery Channel:** `{product.delivery_channel.channel_type}` (`{product.delivery_channel.service_name}`; tools: `{', '.join(product.delivery_channel.tools)}`)",
                f"- **Capacity & Lead Time:** Up to `{product.capacity.max_concurrent_pilots}` concurrent pilots, `{product.capacity.typical_lead_days}` simulated days typical lead time.",
                "",
                "### What It Delivers",
                "",
            ]
        )
        for item in product.deliverables:
            lines.append(f"- {item}")
        lines.extend(["", "### Proven Capabilities & Backing Evidence", ""])
        for ev in product.evidence:
            lines.append(
                f"- **`{ev.claim_id}`**: {ev.statement} "
                f"*(Evidence: [`{ev.file_path}`]({ev.file_path}); Week 2 ref: `{ev.source_repo_ref}`; measured `{ev.measured_at}`)*"
            )
        lines.extend(["", "### What It Does NOT Do (Explicit Non-Capabilities)", ""])
        for nc in product.non_capabilities:
            lines.append(f"- {nc}")
        if product.objections:
            lines.extend(["", "### Approved Objection Responses", ""])
            for obj in product.objections:
                refs = ", ".join(f"`{cid}`" for cid in obj.evidence_claim_ids)
                lines.append(f"- **`{obj.topic}`:** {obj.response} *(Backed by {refs})*")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def generate_rules_markdown(bundle: RegistryBundle) -> str:
    """Render RULES.md directly from owner registry rules."""
    owner = bundle.owner
    lines: list[str] = [
        "# Owner Rules & Policy Tiers",
        "",
        "> Auto-generated from `registries/entries/owner.yaml`. Every rule names its owner, scope, effective timestamp, and enforced policy tier.",
        "",
        f"**Business Owner:** {owner.name} (`{owner.contact.email}`)  ",
        f"**System Identity:** `{owner.system_identity.agent_system_name}` (`{owner.system_identity.sender_identity}`, `test_mode_only={owner.system_identity.test_mode_only}`)  ",
        f"**Goal:** `{owner.goal.metric} >= {owner.goal.target}` in `{owner.goal.horizon_weeks}` weeks (secondary: `{owner.goal.secondary_metric} >= {owner.goal.secondary_target}`)  ",
        f"**Daily Spend Limit:** `${owner.limits.max_spend_usd_per_day:.2f}` USD/day | **Max Outreach/Day:** `{owner.limits.max_outreach_per_day}` | **Max Follow-ups/Prospect:** `{owner.limits.max_followups_per_prospect}`",
        "",
        "## Numbered Rules",
        "",
        "| # | Title | Owner | Scope | Target | Policy Tier | Effective At | Rule |",
        "| ---: | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for r in owner.rules:
        lines.append(
            f"| {r.id} | {r.title} | {r.owner} | `{r.scope}` | `{r.scope_target}` | `{r.policy_tier}` | `{r.effective_at}` | {r.text} |"
        )
    lines.append("")
    return "\n".join(lines)


def sync_truth_docs(repo_root: Path) -> None:
    """Regenerate OFFER.md and RULES.md from validated registries."""
    bundle = load_registries(repo_root, verify_evidence=True)
    (repo_root / "OFFER.md").write_text(generate_offer_markdown(bundle), encoding="utf-8")
    (repo_root / "RULES.md").write_text(generate_rules_markdown(bundle), encoding="utf-8")
