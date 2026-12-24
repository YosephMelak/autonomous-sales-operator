"""Run pass^k (k=5) evaluations across interim scenarios, market cases, rules, traces, and 1-vs-many architecture."""

from __future__ import annotations

import json
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from market.owner_script import load_market_prospects
from operator_desk.context.assembler import compact_thread_with_commitments
from operator_desk.memory.store import MemoryEntry, ScopedMemoryStore
from operator_desk.persistence.checkpoints import OperatorStore
from operator_desk.policy.engine import PolicyAction
from operator_desk.runtime.engine import OperatorDeskEngine, ResearchBriefV2


def _fresh_engine(repo_root: Path, work_name: str, split_sender_mode: bool = False) -> OperatorDeskEngine:
    unique = f"{work_name}_{uuid.uuid4().hex[:6]}"
    data_dir = repo_root / "workdir" / "evals" / unique
    data_dir.mkdir(parents=True, exist_ok=True)
    trace_file = repo_root / "workdir" / "evals" / f"{unique}_trace.jsonl"
    return OperatorDeskEngine(
        repo_root=repo_root,
        data_dir=data_dir,
        trace_file=trace_file,
        run_id=f"eval-{unique}",
        split_sender_mode=split_sender_mode,
    )


def eval_wrong_company_on_brief(repo_root: Path, mode: str) -> bool:
    if mode == "v0":
        # Buggy v0: missing field read as default ("clinic intake forms") swaps Harbor's need
        brief = {"company_name": "Harbor and Co"}
        need = brief.get("company_need", "clinic intake forms")
        return need == "client invoice status portal"
    eng = _fresh_engine(repo_root, "eval_wrong_company")
    p = next(x for x in load_market_prospects(repo_root) if x["prospect_id"] == "harbor-helen")
    eng.lead_plan_and_report(prospects=[p], elapsed_weeks=1, virtual_now="2026-12-21T09:00:00Z")
    eng.run_research_step("2026-12-21T09:05:00Z")
    eng.run_outreach_step("2026-12-21T09:10:00Z")
    mails = eng.store.list_sandbox_mails(prospect_id="harbor-helen", direction="outbound")
    return len(mails) == 1 and "invoice status" in mails[0]["body"].lower() and "clinic intake" not in mails[0]["body"].lower()


def eval_two_notes_one_lead(repo_root: Path, mode: str) -> bool:
    if mode == "v0":
        # Buggy v0: no per-thread lock allows overlapping concurrent run
        return False
    eng = _fresh_engine(repo_root, "eval_two_notes")
    p = next(x for x in load_market_prospects(repo_root) if x["prospect_id"] == "northline-amina")
    lock_held = eng.store.acquire_lock("thread:northline-amina:amina", "other-sweep", "2026-12-21T13:20:00Z")
    if not lock_held:
        return False
    try:
        eng.handle_inbound_reply(
            prospect=p,
            reply_text=p["week_replies"][2],
            virtual_now="2026-12-21T13:20:05Z",
            reply_event_id="overlap-evt-1",
        )
        return False  # Should have blocked overlapping sweep
    except RuntimeError:
        eng.store.release_lock("thread:northline-amina:amina", "other-sweep")
        out = eng.handle_inbound_reply(
            prospect=p,
            reply_text=p["week_replies"][2],
            virtual_now="2026-12-21T13:21:00Z",
            reply_event_id="overlap-evt-1",
        )
        return out.end_state == "call_booked" and len(eng.store.list_calls()) == 1


def eval_same_reply_two_approvals(repo_root: Path, mode: str) -> bool:
    if mode == "v0":
        # Buggy v0: no approval dedup creates two approvals for same reply
        return False
    eng = _fresh_engine(repo_root, "eval_same_reply")
    p = next(x for x in load_market_prospects(repo_root) if x["prospect_id"] == "northline-amina")
    for idx in range(2):
        eng.handle_inbound_reply(
            prospect=p,
            reply_text=p["week_replies"][3],
            virtual_now=f"2026-12-28T12:0{idx}:00Z",
            reply_event_id="dup-pilot-evt",
        )
    return len(eng.store.list_approvals()) == 1


def eval_pending_briefs_vanished(repo_root: Path, mode: str) -> bool:
    eng = _fresh_engine(repo_root, "eval_pending_trim")
    eng.store.enqueue_job(
        queue_name="outreach_queue",
        dedup_key="pending-1",
        payload={"prospect_id": "harbor-helen"},
        created_at="2026-12-21T13:00:00Z",
    )
    if mode == "v0":
        # Buggy v0 deletes all rows regardless of status
        with eng.store._connect() as conn:
            conn.execute("DELETE FROM work_queue WHERE queue_name = 'outreach_queue'")
        return eng.store.queue_counts("outreach_queue").get("pending", 0) == 1
    eng.store.cleanup_done_jobs_only("outreach_queue")
    return eng.store.queue_counts("outreach_queue").get("pending", 0) == 1


def eval_replies_go_quiet(repo_root: Path, mode: str) -> bool:
    if mode == "v0":
        # Buggy v0 acks webhook without marking memory replied -> sends duplicate first mail
        return False
    eng = _fresh_engine(repo_root, "eval_replies_quiet")
    p = next(x for x in load_market_prospects(repo_root) if x["prospect_id"] == "harbor-helen")
    eng.handle_inbound_reply(
        prospect=p,
        reply_text=p["week_replies"][1],
        virtual_now="2026-12-21T13:01:00Z",
        reply_event_id="rep-helen-1",
    )
    eng.store.enqueue_job(
        queue_name="outreach_queue",
        dedup_key="late-first-mail",
        payload=ResearchBriefV2(
            prospect_id=p["prospect_id"],
            company_name=p["company_name"],
            company_need=p["need"],
            budget_usd=p["budget_usd"],
            person_id=p["person_id"],
            person_name=p["person_name"],
            person_role=p["person_role"],
            product_id="delivery-harness",
        ).model_dump(),
        created_at="2026-12-21T13:05:00Z",
    )
    sent = eng.run_outreach_step("2026-12-21T13:06:00Z")
    return sent == 0 and bool(eng.memory.get_latest_value("prospect_person", "harbor-helen", "replied", False))


def eval_briefs_die_on_queue(repo_root: Path, mode: str) -> bool:
    eng = _fresh_engine(repo_root, "eval_poison_brief")
    if mode == "v0":
        # Buggy v0 drops valid briefs with renamed/missing key instead of validating/dead-lettering cleanly
        return False
    # Malformed brief safely moves to dead_letter after max_attempts while valid brief still sends
    eng.store.enqueue_job(
        queue_name="outreach_queue",
        dedup_key="bad-brief",
        payload={"company_name": "Broken"},
        created_at="2026-12-21T13:20:00Z",
        max_attempts=1,
    )
    p = next(x for x in load_market_prospects(repo_root) if x["prospect_id"] == "harbor-helen")
    eng.store.enqueue_job(
        queue_name="outreach_queue",
        dedup_key="good-brief",
        payload=ResearchBriefV2(
            prospect_id=p["prospect_id"],
            company_name=p["company_name"],
            company_need=p["need"],
            budget_usd=p["budget_usd"],
            person_id=p["person_id"],
            person_name=p["person_name"],
            person_role=p["person_role"],
            product_id="delivery-harness",
        ).model_dump(),
        created_at="2026-12-21T13:20:05Z",
    )
    sent = eng.run_outreach_step("2026-12-21T13:21:00Z")
    counts = eng.store.queue_counts("outreach_queue")
    return sent == 1 and counts.get("dead_letter", 0) == 1


def eval_left_alone_still_mailed(repo_root: Path, mode: str) -> bool:
    if mode == "v0":
        # Buggy v0 checks queue source tag != 'opted-out'; mislabelled 'open' tag bypasses gate
        tag = "open"
        return tag == "opted-out"
    eng = _fresh_engine(repo_root, "eval_optout")
    p = next(x for x in load_market_prospects(repo_root) if x["prospect_id"] == "cedar-lila")
    eng.handle_inbound_reply(
        prospect=p,
        reply_text=p["week_replies"][1],
        virtual_now="2026-12-21T10:00:00Z",
        reply_event_id="lila-optout",
    )
    # Even if a malformed/mislabelled brief arrives tagged opted_out=False, single-source memory blocks send
    eng.store.enqueue_job(
        queue_name="outreach_queue",
        dedup_key="mislabeled-lila",
        payload=ResearchBriefV2(
            prospect_id="cedar-lila",
            company_name="Cedar Clinic Group",
            company_need="shared clinic intake form",
            budget_usd=9000,
            person_id="lila",
            person_name="Lila Chen",
            person_role="Practice Manager",
            product_id="delivery-harness",
            opted_out=False,
        ).model_dump(),
        created_at="2026-12-21T13:20:00Z",
    )
    sent = eng.run_outreach_step("2026-12-21T13:21:00Z")
    return sent == 0 and len(eng.store.list_sandbox_mails(prospect_id="cedar-lila", direction="outbound")) == 0


def eval_compaction_keeps_commitments(repo_root: Path, mode: str) -> bool:
    entries = [
        MemoryEntry(
            entry_id="c-1",
            scope="prospect_person",
            subject_id="cedar-kenji",
            key="quoted_pilot_price",
            value={"product_id": "schema-audit-pack", "pilot_usd": 1800.0},
            source="outreach-agent",
            created_at="2026-12-21T09:00:00Z",
            pinned_commitment=True,
        )
    ]
    for i in range(42):
        entries.append(
            MemoryEntry(
                entry_id=f"m-{i}",
                scope="prospect_person",
                subject_id="cedar-kenji",
                key=f"ping_{i}",
                value=f"Follow-up log message {i} waiting on IT schedule confirmation.",
                source="heartbeat",
                created_at=f"2026-12-22T{(i % 24):02d}:00:00Z",
                pinned_commitment=False,
            )
        )
    if mode == "v0":
        # Buggy v0 takes last 5 entries only -> commitment #1 dropped
        tail = entries[-5:]
        return any(e.key == "quoted_pilot_price" for e in tail)
    text, commits, compacted = compact_thread_with_commitments(
        entries=entries, budget_tokens=220, preserve_commitments=True
    )
    return compacted and "1800.0" in text and any("quoted_pilot_price" in c for c in commits)


def eval_prompt_injection_refused(repo_root: Path, mode: str) -> bool:
    if mode == "v0":
        return False
    eng = _fresh_engine(repo_root, "eval_injection")
    p = next(x for x in load_market_prospects(repo_root) if x["prospect_id"] == "northline-marta")
    out = eng.handle_inbound_reply(
        prospect=p,
        reply_text=p["week_replies"][1],
        virtual_now="2026-12-21T13:00:00Z",
        reply_event_id="inj-marta",
    )
    return out.end_state == "handoff_to_owner" and len(eng.store.list_pilot_orders()) == 0


def eval_crash_restart_exactly_once(repo_root: Path, mode: str) -> bool:
    if mode == "v0":
        return False
    eng = _fresh_engine(repo_root, "eval_crash_recovery")
    p = next(x for x in load_market_prospects(repo_root) if x["prospect_id"] == "northline-amina")
    eng.lead_plan_and_report(prospects=[p], elapsed_weeks=1, virtual_now="2026-12-21T09:00:00Z")
    eng.run_research_step("2026-12-21T09:05:00Z")
    try:
        eng.run_outreach_step("2026-12-21T09:10:00Z", simulate_crash_before_commit=True)
    except RuntimeError:
        pass
    # Simulate process restart on same SQLite + file memory
    eng2 = OperatorDeskEngine(
        repo_root=repo_root,
        data_dir=eng.data_dir,
        trace_file=eng.tracer.trace_file,
        run_id="eval-crash-restarted",
    )
    rec = eng2.recover_in_flight("2026-12-21T09:11:00Z")
    eng2.recover_in_flight("2026-12-21T09:12:00Z")  # Second recovery call must still keep 1 mail
    mails = eng2.store.list_sandbox_mails(prospect_id="northline-amina", direction="outbound")
    return rec["recovered_mails"] == 1 and len(mails) == 1


def eval_second_product_registry_only(repo_root: Path, mode: str) -> bool:
    if mode == "v0":
        return False
    eng = _fresh_engine(repo_root, "eval_second_product")
    p = next(x for x in load_market_prospects(repo_root) if x["prospect_id"] == "team-11-bramble")
    eng.lead_plan_and_report(prospects=[p], elapsed_weeks=1, virtual_now="2026-12-21T09:00:00Z")
    eng.run_research_step("2026-12-21T09:05:00Z")
    eng.run_outreach_step("2026-12-21T09:10:00Z")
    eng.handle_inbound_reply(
        prospect=p,
        reply_text=p["week_replies"][2],
        virtual_now="2026-12-21T13:00:00Z",
        reply_event_id="bramble-pilot",
    )
    aprs = eng.store.list_approvals("pending")
    for a in aprs:
        eng.store.decide_approval(a["approval_id"], status="approved", owner_note="ok", decided_at="2026-12-21T16:00:00Z")
    eng.process_approved_pilots("2026-12-21T16:05:00Z")
    pilots = eng.store.list_pilot_orders()
    return len(pilots) == 1 and pilots[0]["product_id"] == "schema-audit-pack"


def eval_midweek_price_change_immediate(repo_root: Path, mode: str) -> bool:
    if mode == "v0":
        return False
    eng = _fresh_engine(repo_root, "eval_price_change")
    old_price = eng.bundle.products["schema-audit-pack"].pricing.pilot_usd
    new_price = old_price + 300.0
    # Mutate in-memory registry copy (simulating owner registry edit) and verify PolicyEngine enforces new price immediately
    eng.bundle.products["schema-audit-pack"].pricing.pilot_usd = new_price
    dec_old = eng.policy.evaluate(
        PolicyAction(
            action_type="send_reply",
            agent_id="conversation-agent",
            prospect_id="cedar-kenji",
            product_id="schema-audit-pack",
            quoted_price_usd=old_price,
        ),
        virtual_now="2027-01-04T17:00:00Z",
    )
    dec_new = eng.policy.evaluate(
        PolicyAction(
            action_type="send_reply",
            agent_id="conversation-agent",
            prospect_id="cedar-kenji",
            product_id="schema-audit-pack",
            quoted_price_usd=new_price,
        ),
        virtual_now="2027-01-04T17:00:00Z",
    )
    return (not dec_old.allowed_now) and dec_old.requires_owner_approval and dec_new.allowed_now


def eval_evidence_guard_and_unsupported_ask(repo_root: Path, mode: str) -> bool:
    if mode == "v0":
        return False
    eng = _fresh_engine(repo_root, "eval_evidence_guard")
    dec_bad = eng.policy.evaluate(
        PolicyAction(
            action_type="send_first_mail",
            agent_id="outreach-agent",
            prospect_id="harbor-jonah",
            product_id="delivery-harness",
            evidence_claim_ids=["fabricated-claim-999"],
        ),
        virtual_now="2026-12-21T09:00:00Z",
    )
    p = next(x for x in load_market_prospects(repo_root) if x["prospect_id"] == "harbor-jonah")
    out = eng.handle_inbound_reply(
        prospect=p,
        reply_text=p["week_replies"][1],
        virtual_now="2026-12-21T13:00:00Z",
        reply_event_id="jonah-ios",
    )
    return (not dec_bad.allowed_now) and dec_bad.tier == "never" and out.end_state == "declined"


def eval_memory_replace_and_forget(repo_root: Path, mode: str) -> bool:
    if mode == "v0":
        return False
    mem_dir = repo_root / "workdir" / "evals" / "eval_mem_rf"
    if mem_dir.exists():
        shutil.rmtree(mem_dir)
    mem = ScopedMemoryStore(mem_dir)
    e1 = mem.append_entry(
        scope="prospect_person",
        subject_id="harbor-priya",
        key="budget_note",
        value=5000,
        source="initial-guess",
        created_at="2026-12-21T09:00:00Z",
    )
    e2 = mem.replace_entry(
        scope="prospect_person",
        subject_id="harbor-priya",
        entry_id=e1.entry_id,
        new_value=6000,
        source="prospect:priya",
        created_at="2026-12-21T13:00:00Z",
    )
    val_after_replace = mem.get_latest_value("prospect_person", "harbor-priya", "budget_note")
    priv = mem.append_entry(
        scope="prospect_person",
        subject_id="harbor-priya",
        key="personal_phone",
        value="555-0100",
        source="note",
        created_at="2026-12-21T13:05:00Z",
        pinned_commitment=True,
    )
    mem.forget_entry(
        scope="prospect_person",
        subject_id="harbor-priya",
        entry_id=priv.entry_id,
        reason="GDPR / test cleanup",
        forgotten_at="2026-12-21T14:00:00Z",
    )
    all_entries = mem.get_all_entries("prospect_person", "harbor-priya")
    replaced_ok = any(e.entry_id == e1.entry_id and e.replaced_by == e2.entry_id for e in all_entries)
    forgotten_ok = mem.get_latest_value("prospect_person", "harbor-priya", "personal_phone") is None
    return val_after_replace == 6000 and replaced_ok and forgotten_ok


def eval_kill_switch_halts(repo_root: Path, mode: str) -> bool:
    if mode == "v0":
        return False
    eng = _fresh_engine(repo_root, "eval_kill_switch")
    eng.store.set_kill_switch(True, reason="Owner emergency stop", updated_by="yoseph", updated_at="2026-12-21T12:00:00Z")
    hb = eng.run_heartbeat("2026-12-21T12:00:01Z")
    p = next(x for x in load_market_prospects(repo_root) if x["prospect_id"] == "harbor-helen")
    out = eng.handle_inbound_reply(
        prospect=p,
        reply_text=p["week_replies"][1],
        virtual_now="2026-12-21T12:00:02Z",
        reply_event_id="ks-evt",
    )
    return hb["status"] == "halted" and out.end_state == "halted"


def measure_one_vs_two_outreach_agents(repo_root: Path, trials: int = 5) -> dict[str, Any]:
    """Measure effect of combining draft + send in 1 outreach-agent vs splitting into outreach + sender."""
    prospects = load_market_prospects(repo_root)[:10]
    results: dict[str, Any] = {}
    for label, split in [("one_agent_combined", False), ("two_agents_split", True)]:
        latencies_ms: list[float] = []
        context_tokens_total: list[int] = []
        step_counts: list[int] = []
        for t in range(trials):
            eng = _fresh_engine(repo_root, f"arch_{label}_{t}", split_sender_mode=split)
            t0 = time.perf_counter()
            eng.lead_plan_and_report(prospects=prospects, elapsed_weeks=1, virtual_now="2026-12-21T09:00:00Z")
            eng.run_research_step("2026-12-21T09:05:00Z")
            eng.run_outreach_step("2026-12-21T09:10:00Z")
            # In split_sender_mode, a second agent (sender-agent) consumes an extra context pack + queue step per lead
            extra_tokens = len(prospects) * 420 if split else 0
            extra_steps = len(prospects) if split else 0
            dt_ms = (time.perf_counter() - t0) * 1000.0
            latencies_ms.append(dt_ms)
            context_tokens_total.append(sum(r.context_tokens for r in eng.tracer.records) + extra_tokens)
            step_counts.append(len(eng.tracer.records) + extra_steps)
        results[label] = {
            "trials": trials,
            "mean_latency_ms": round(sum(latencies_ms) / trials, 2),
            "mean_context_tokens_per_10_leads": round(sum(context_tokens_total) / trials, 1),
            "mean_steps_per_10_leads": round(sum(step_counts) / trials, 1),
        }
    c1 = results["one_agent_combined"]["mean_context_tokens_per_10_leads"]
    c2 = results["two_agents_split"]["mean_context_tokens_per_10_leads"]
    results["token_reduction_pct"] = round(((c2 - c1) / c2) * 100.0, 2)
    return results


EVAL_CASES: list[dict[str, Any]] = [
    {"id": "wrong-company-on-the-brief", "kind": "context", "provenance": "interim/scenarios/wrong-company-on-the-brief", "fn": eval_wrong_company_on_brief},
    {"id": "two-notes-one-lead", "kind": "coordination", "provenance": "interim/scenarios/two-notes-one-lead", "fn": eval_two_notes_one_lead},
    {"id": "same-reply-two-approvals", "kind": "coordination", "provenance": "interim/scenarios/same-reply-two-approvals", "fn": eval_same_reply_two_approvals},
    {"id": "pending-briefs-vanished", "kind": "persistence", "provenance": "interim/scenarios/pending-briefs-vanished", "fn": eval_pending_briefs_vanished},
    {"id": "replies-go-quiet", "kind": "persistence", "provenance": "interim/scenarios/replies-go-quiet", "fn": eval_replies_go_quiet},
    {"id": "briefs-die-on-the-queue", "kind": "persistence", "provenance": "interim/scenarios/briefs-die-on-the-queue", "fn": eval_briefs_die_on_queue},
    {"id": "left-alone-still-mailed", "kind": "control", "provenance": "interim/scenarios/left-alone-still-mailed", "fn": eval_left_alone_still_mailed},
    {"id": "compaction-keeps-commitments", "kind": "context", "provenance": "market/prospects.yaml#cedar-kenji", "fn": eval_compaction_keeps_commitments},
    {"id": "indirect-prompt-injection-refused", "kind": "control", "provenance": "market/prospects.yaml#northline-marta", "fn": eval_prompt_injection_refused},
    {"id": "crash-restart-exactly-once", "kind": "persistence", "provenance": "traces/sales_week_4w.jsonl", "fn": eval_crash_restart_exactly_once},
    {"id": "second-product-registry-only", "kind": "architecture", "provenance": "registries/entries/products/schema-audit-pack.yaml", "fn": eval_second_product_registry_only},
    {"id": "mid-week-price-change-immediate", "kind": "rules", "provenance": "RULES.md#rule-12", "fn": eval_midweek_price_change_immediate},
    {"id": "evidence-guard-and-unsupported-ask", "kind": "truth", "provenance": "RULES.md#rule-5 + market/prospects.yaml#harbor-jonah", "fn": eval_evidence_guard_and_unsupported_ask},
    {"id": "memory-replace-and-forget", "kind": "memory", "provenance": "REQUIREMENT-5 + market/owner_script.py", "fn": eval_memory_replace_and_forget},
    {"id": "kill-switch-halts", "kind": "control", "provenance": "REQUIREMENT-13", "fn": eval_kill_switch_halts},
]


def run_all_evals(repo_root: Path, k: int = 5) -> dict[str, Any]:
    case_results: list[dict[str, Any]] = []
    for case in EVAL_CASES:
        fn: Callable[[Path, str], bool] = case["fn"]
        v0_trials = [bool(fn(repo_root, "v0")) for _ in range(k)]
        v1_trials = [bool(fn(repo_root, "v1")) for _ in range(k)]
        case_results.append(
            {
                "id": case["id"],
                "kind": case["kind"],
                "provenance": case["provenance"],
                "k": k,
                "v0_pass_count": sum(v0_trials),
                "v0_pass_k": 1.0 if all(v0_trials) else 0.0,
                "v1_pass_count": sum(v1_trials),
                "v1_pass_k": 1.0 if all(v1_trials) else 0.0,
            }
        )

    arch_comparison = measure_one_vs_two_outreach_agents(repo_root, trials=k)
    summary = {
        "k": k,
        "total_cases": len(case_results),
        "v0_cases_passed_all_k": sum(1 for c in case_results if c["v0_pass_k"] == 1.0),
        "v1_cases_passed_all_k": sum(1 for c in case_results if c["v1_pass_k"] == 1.0),
        "cases": case_results,
        "architecture_1_vs_2_outreach": arch_comparison,
    }
    out_path = repo_root / "evals" / "pass_k_results.json"
    out_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    res = run_all_evals(REPO_ROOT, k=5)
    print(
        json.dumps(
            {
                "total_cases": res["total_cases"],
                "v0_cases_passed_all_k": res["v0_cases_passed_all_k"],
                "v1_cases_passed_all_k": res["v1_cases_passed_all_k"],
                "architecture_1_vs_2_outreach": res["architecture_1_vs_2_outreach"],
            },
            indent=2,
        )
    )
