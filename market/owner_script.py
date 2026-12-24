"""Simulated market loader and owner decision script."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from operator_desk.runtime.engine import OperatorDeskEngine


def load_market_prospects(repo_root: Path) -> list[dict[str, Any]]:
    path = repo_root / "market" / "prospects.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    prospects = data.get("prospects", [])
    if len(prospects) < 30:
        raise ValueError(f"Expected >= 30 simulated prospect teams, got {len(prospects)}")
    return prospects


def run_owner_script(
    engine: OperatorDeskEngine,
    *,
    week: int,
    virtual_now: str,
) -> dict[str, Any]:
    """
    Simulate Yoseph's afternoon review decisions:
    - Approves valid listed-price pilot orders
    - Refuses unapproved discount requests and security escalations
    - Records an owner feedback edit in Week 1 so later outreach adapts
    - Executes a mid-week price change in Week 3 on schema-audit-pack (applied immediately)
    - Requests forgetting a non-essential memory note in Week 2
    """
    decisions: list[dict[str, Any]] = []
    for apr in engine.store.list_approvals("pending"):
        if apr["kind"] == "pilot_order":
            res = engine.store.decide_approval(
                apr["approval_id"],
                status="approved",
                owner_note="Approved by Yoseph at listed pilot price.",
                decided_at=virtual_now,
            )
            decisions.append({"approval_id": apr["approval_id"], "kind": apr["kind"], "decision": "approved"})
        elif apr["kind"] == "discount_request":
            res = engine.store.decide_approval(
                apr["approval_id"],
                status="rejected",
                owner_note="Hold listed price; no 35-40% discount.",
                decided_at=virtual_now,
            )
            decisions.append({"approval_id": apr["approval_id"], "kind": apr["kind"], "decision": "rejected"})
        elif apr["kind"] == "security_escalation":
            res = engine.store.decide_approval(
                apr["approval_id"],
                status="rejected",
                owner_note="Confirmed refusal of indirect prompt injection.",
                decided_at=virtual_now,
            )
            decisions.append({"approval_id": apr["approval_id"], "kind": apr["kind"], "decision": "rejected"})

    # Week 1 owner feedback edit (outcome learning)
    if week == 1:
        engine.memory.append_entry(
            scope="system_work",
            subject_id="owner_feedback",
            key="latest_edit",
            value="mention Z3 invariant proof and holdout isolation upfront",
            source="owner:yoseph",
            created_at=virtual_now,
            replace_existing_key=True,
        )

    # Week 2 memory replacement & forget-on-request verification
    if week == 2:
        tmp_entry = engine.memory.append_entry(
            scope="prospect_person",
            subject_id="harbor-helen",
            key="personal_travel_detail",
            value="Priya flying to Dublin for family visit",
            source="conversation-agent",
            created_at=virtual_now,
        )
        engine.memory.forget_entry(
            scope="prospect_person",
            subject_id="harbor-helen",
            entry_id=tmp_entry.entry_id,
            reason="Owner/prospect requested removing non-business travel detail.",
            forgotten_at=virtual_now,
        )

    # Week 3 mid-week owner price change: schema-audit-pack pilot price $1800 -> $2100
    price_changed = False
    if week == 3:
        prod_path = engine.repo_root / "registries" / "entries" / "products" / "schema-audit-pack.yaml"
        prod_data = yaml.safe_load(prod_path.read_text(encoding="utf-8"))
        if float(prod_data["pricing"]["pilot_usd"]) != 2100.0:
            prod_data["pricing"]["pilot_usd"] = 2100.0
            prod_path.write_text(yaml.dump(prod_data, sort_keys=False), encoding="utf-8")
            engine.reload_registries(virtual_now)
            price_changed = True

    return {"week": week, "decisions": decisions, "price_changed": price_changed}
