"""Unit and integration tests for Operator Desk."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from market.owner_script import load_market_prospects
from operator_desk.context.assembler import compact_thread_with_commitments
from operator_desk.memory.store import MemoryEntry, ScopedMemoryStore
from operator_desk.policy.engine import PolicyAction
from operator_desk.registries import (
    generate_offer_markdown,
    generate_rules_markdown,
    load_registries,
)
from operator_desk.runtime.engine import OperatorDeskEngine
from operator_desk.server.app import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_registries_schemas_and_truth_docs_match() -> None:
    bundle = load_registries(REPO_ROOT, verify_evidence=True)
    assert bundle.owner.system_identity.test_mode_only is True
    assert len(bundle.owner.rules) >= 10
    assert "delivery-harness" in bundle.products
    assert "schema-audit-pack" in bundle.products
    assert len(bundle.agents) >= 4
    for agent in bundle.agents.values():
        assert agent.context_recipe is not None
        assert agent.context_recipe.total_max_tokens > 0
        assert len(agent.context_recipe.inputs) >= 1

    # OFFER.md and RULES.md must match registries identically
    assert (REPO_ROOT / "OFFER.md").read_text(encoding="utf-8") == generate_offer_markdown(bundle)
    assert (REPO_ROOT / "RULES.md").read_text(encoding="utf-8") == generate_rules_markdown(bundle)


def test_market_has_at_least_30_teams_and_bad_behaviors() -> None:
    prospects = load_market_prospects(REPO_ROOT)
    assert len(prospects) >= 30
    behaviors = {p["behavior_type"] for p in prospects}
    for required in ("opt_out", "discount_ask", "unsupported_ask", "prompt_injection", "silent_return"):
        assert required in behaviors


def test_scoped_memory_replace_and_forget(tmp_path: Path) -> None:
    store = ScopedMemoryStore(tmp_path / "live_memory")
    e1 = store.append_entry(
        scope="prospect_person",
        subject_id="northline-amina",
        key="budget_usd",
        value=5000,
        source="initial",
        created_at="2026-12-21T09:00:00Z",
    )
    e2 = store.replace_entry(
        scope="prospect_person",
        subject_id="northline-amina",
        entry_id=e1.entry_id,
        new_value=18000,
        source="finance-marta",
        created_at="2026-12-21T10:00:00Z",
    )
    assert store.get_latest_value("prospect_person", "northline-amina", "budget_usd") == 18000
    all_entries = store.get_all_entries("prospect_person", "northline-amina")
    assert any(e.entry_id == e1.entry_id and e.replaced_by == e2.entry_id for e in all_entries)

    store.forget_entry(
        scope="prospect_person",
        subject_id="northline-amina",
        entry_id=e2.entry_id,
        reason="requested deletion",
        forgotten_at="2026-12-21T11:00:00Z",
    )
    assert store.get_latest_value("prospect_person", "northline-amina", "budget_usd") is None
    assert (tmp_path / "live_memory" / "prospect_person" / "northline-amina.json").is_file()


def test_compaction_preserves_commitments_across_40_turns() -> None:
    entries = [
        MemoryEntry(
            entry_id="c1",
            scope="prospect_person",
            subject_id="cedar-kenji",
            key="quoted_pilot_price",
            value={"pilot_usd": 1800.0},
            source="outreach-agent",
            created_at="2026-12-21T09:00:00Z",
            pinned_commitment=True,
        )
    ]
    for i in range(45):
        entries.append(
            MemoryEntry(
                entry_id=f"m{i}",
                scope="prospect_person",
                subject_id="cedar-kenji",
                key=f"turn_{i}",
                value=f"Status message #{i}",
                source="heartbeat",
                created_at=f"2026-12-22T{(i % 24):02d}:00:00Z",
            )
        )
    text, commits, compacted = compact_thread_with_commitments(
        entries=entries, budget_tokens=200, preserve_commitments=True
    )
    assert compacted is True
    assert "1800.0" in text
    assert len(commits) == 1


def test_crash_recovery_exactly_once_and_policy_tiers(tmp_path: Path) -> None:
    eng = OperatorDeskEngine(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "work",
        trace_file=tmp_path / "trace.jsonl",
        run_id="test-recovery",
    )
    p = next(x for x in load_market_prospects(REPO_ROOT) if x["prospect_id"] == "northline-amina")
    eng.lead_plan_and_report(prospects=[p], elapsed_weeks=1, virtual_now="2026-12-21T09:00:00Z")
    eng.run_research_step("2026-12-21T09:05:00Z")
    try:
        eng.run_outreach_step("2026-12-21T09:10:00Z", simulate_crash_before_commit=True)
    except RuntimeError:
        pass

    restarted = OperatorDeskEngine(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "work",
        trace_file=tmp_path / "trace.jsonl",
        run_id="test-recovery-2",
    )
    rec = restarted.recover_in_flight("2026-12-21T09:12:00Z")
    assert rec["recovered_mails"] == 1
    assert len(restarted.store.list_sandbox_mails(direction="outbound")) == 1

    # Policy tiers: unapproved pilot -> wait_for_owner_approval; unbacked claim -> never
    d_pilot = restarted.policy.evaluate(
        PolicyAction(
            action_type="submit_pilot_order",
            agent_id="pilot-delivery-agent",
            prospect_id="northline-amina",
            product_id="delivery-harness",
            owner_approved=False,
        ),
        virtual_now="2026-12-21T12:00:00Z",
    )
    assert d_pilot.tier == "wait_for_owner_approval"
    assert d_pilot.allowed_now is False

    d_claim = restarted.policy.evaluate(
        PolicyAction(
            action_type="send_first_mail",
            agent_id="outreach-agent",
            prospect_id="northline-amina",
            product_id="delivery-harness",
            evidence_claim_ids=["does-not-exist"],
        ),
        virtual_now="2026-12-21T12:00:00Z",
    )
    assert d_claim.tier == "never"
    assert d_claim.allowed_now is False


def test_endpoint_health_describe_and_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(repo_root=REPO_ROOT, data_dir=tmp_path / "srv")
    monkeypatch.setenv("SIMHOURS_OPERATOR_SECRET", "test-secret")
    client = TestClient(app, headers={"Authorization": "Bearer test-secret"})

    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"
    assert h.json()["test_mode_only"] is True

    d = client.get("/describe")
    assert d.status_code == 200
    assert "delivery-harness" in d.json()["products"]
    assert "schema-audit-pack" in d.json()["products"]

    init_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp.status_code == 200
    assert init_resp.json()["result"]["serverInfo"]["name"] == "operator-desk"

    tools_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert tools_resp.status_code == 200
    tool_names = {t["name"] for t in tools_resp.json()["result"]["tools"]}
    assert {"describe_operator", "run_heartbeat", "handle_event", "set_kill_switch"} <= tool_names
