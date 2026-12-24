"""Run the compressed 4-week simulated sales cycle, saving snapshots, traces, and summary metrics."""

from __future__ import annotations

import json
import shutil
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from market.owner_script import load_market_prospects, run_owner_script
from operator_desk.registries.loader import sync_truth_docs
from operator_desk.runtime.engine import OperatorDeskEngine
from operator_desk.runtime.learning import ForecastRecord, record_and_score_forecast


def reset_schema_audit_price(repo_root: Path, pilot_usd: float = 1800.0) -> None:
    prod_path = repo_root / "registries" / "entries" / "products" / "schema-audit-pack.yaml"
    prod_data = yaml.safe_load(prod_path.read_text(encoding="utf-8"))
    prod_data["pricing"]["pilot_usd"] = pilot_usd
    prod_path.write_text(yaml.dump(prod_data, sort_keys=False), encoding="utf-8")
    sync_truth_docs(repo_root)


def run_four_week_sales_cycle(repo_root: Path) -> dict[str, Any]:
    # Start cleanly at base pricing so repeated runs are deterministic
    reset_schema_audit_price(repo_root, 1800.0)

    data_dir = repo_root / "workdir" / "sales_week_4w"
    if data_dir.exists():
        shutil.rmtree(data_dir)
    trace_file = repo_root / "traces" / "sales_week_4w.jsonl"
    if trace_file.exists():
        trace_file.unlink()

    engine = OperatorDeskEngine(
        repo_root=repo_root,
        data_dir=data_dir,
        trace_file=trace_file,
        run_id="sales-week-4w",
    )
    prospects = load_market_prospects(repo_root)
    prospect_by_id = {p["prospect_id"]: p for p in prospects}

    week_dates = {
        1: ("2026-12-21T09:00:00Z", "2026-12-23T16:30:00Z"),
        2: ("2026-12-28T09:00:00Z", "2026-12-28T16:30:00Z"),
        3: ("2027-01-04T09:00:00Z", "2027-01-04T16:30:00Z"),
        4: ("2027-01-11T09:00:00Z", "2027-01-11T16:30:00Z"),
    }
    # The owner allows 15 cold mails a day, so Week 1 outreach takes three days; replies follow it.
    extra_outreach_days = {1: ("2026-12-22T09:00:00Z", "2026-12-23T09:00:00Z")}
    forecasts = {
        1: ForecastRecord(forecast_id="fc-w1", week=1, expected_replies=14, expected_calls=3, expected_pilots=0, strategy_note="Initial 32-team outreach across both products"),
        2: ForecastRecord(forecast_id="fc-w2", week=2, expected_replies=6, expected_calls=4, expected_pilots=1, strategy_note="Apply owner Z3 upfront edit + follow-ups"),
        3: ForecastRecord(forecast_id="fc-w3", week=3, expected_replies=4, expected_calls=2, expected_pilots=2, strategy_note="Close ready pilots + apply Week 3 audit price update"),
        4: ForecastRecord(forecast_id="fc-w4", week=4, expected_replies=2, expected_calls=2, expected_pilots=1, strategy_note="Convert returning silent leads with preserved commitments"),
    }

    restart_events: list[dict[str, Any]] = []
    weekly_reports: list[dict[str, Any]] = []

    for week in (1, 2, 3, 4):
        morning_ts, afternoon_ts = week_dates[week]
        calls_before = len(engine.store.list_calls())
        pilots_before = len(engine.store.list_pilot_orders())

        goal_report = engine.lead_plan_and_report(
            prospects=prospects,
            elapsed_weeks=week,
            virtual_now=morning_ts,
            forecast=forecasts[week],
        )

        # Research new prospects
        engine.run_research_step(morning_ts)

        # Week 1: demonstrate mid-flight crash & exactly-once restart recovery on outreach
        if week == 1:
            # First run normal outreach for 31 prospects, then simulate a crash before commit on a queued item
            engine.store.enqueue_job(
                queue_name="outreach_queue",
                dedup_key="crash-test:northline-amina",
                payload={
                    "schema_version": "2.0",
                    "prospect_id": "northline-amina",
                    "company_name": "Northline Freight",
                    "company_need": "live night-shift dispatch board",
                    "budget_usd": 18000,
                    "person_id": "amina",
                    "person_name": "Amina Bekele",
                    "person_role": "Ops Lead",
                    "product_id": "delivery-harness",
                    "opted_out": False,
                },
                created_at=morning_ts,
            )
            try:
                engine.run_outreach_step(morning_ts, simulate_crash_before_commit=True)
            except RuntimeError as exc:
                # Restart and recover in-flight work exactly once
                rec = engine.recover_in_flight("2026-12-21T09:05:00Z")
                restart_events.append({"week": week, "crash_reason": str(exc), "recovery": rec})
            # Finish remaining outreach queue cleanly
            engine.run_outreach_step("2026-12-21T09:10:00Z")
        else:
            engine.run_outreach_step(morning_ts)

        for day_ts in extra_outreach_days.get(week, ()):
            engine.run_outreach_step(day_ts)

        # Week 4: inject 36 prior turns into cedar-kenji memory to verify commitment-preserving compaction
        if week == 4:
            for idx in range(1, 37):
                engine.memory.append_entry(
                    scope="prospect_person",
                    subject_id="cedar-kenji",
                    key=f"status_ping_{idx}",
                    value=f"Automated follow-up check #{idx}: waiting for IT review",
                    source="system-heartbeat",
                    created_at=f"2027-01-05T{(idx % 24):02d}:00:00Z",
                )

        # Process inbound prospect replies scheduled for this week
        week_replies = 0
        for p in prospects:
            replies = p.get("week_replies") or {}
            if week in replies or str(week) in replies:
                txt = replies.get(week, replies.get(str(week)))
                engine.handle_inbound_reply(
                    prospect=p,
                    reply_text=txt,
                    virtual_now=f"{afternoon_ts[:11]}13:00:00Z",
                    reply_event_id=f"rep-w{week}-{p['prospect_id']}",
                )
                week_replies += 1

        # Week 2: also test duplicate event delivery idempotency (same reply delivered twice)
        if week == 2:
            engine.handle_inbound_reply(
                prospect=prospect_by_id["harbor-helen"],
                reply_text=prospect_by_id["harbor-helen"]["week_replies"][1],
                virtual_now="2026-12-28T13:05:00Z",
                reply_event_id="rep-w1-harbor-helen",  # duplicate!
            )

        # Week 2: schedule follow-ups for silent/no-reply leads (tests follow-up cadence)
        if week == 2:
            for p in prospects:
                pid = p["prospect_id"]
                replied = bool(engine.memory.get_latest_value("prospect_person", pid, "replied", False))
                opted_out = bool(engine.memory.get_latest_value("prospect_person", pid, "opted_out", False))
                if not replied and not opted_out:
                    engine.store.enqueue_job(
                        queue_name="outreach_queue",
                        dedup_key=f"followup-w2:{pid}",
                        payload={
                            "schema_version": "2.0",
                            "prospect_id": pid,
                            "company_name": p["company_name"],
                            "company_need": p["need"],
                            "budget_usd": p["budget_usd"],
                            "person_id": p["person_id"],
                            "person_name": p["person_name"],
                            "person_role": p.get("person_role", "Lead"),
                            "product_id": engine._choose_product_for_prospect(p).id,
                            "opted_out": False,
                            "is_followup": True,
                            "days_since_last_contact": 7,
                        },
                        created_at="2026-12-28T14:00:00Z",
                    )
            engine.run_outreach_step("2026-12-28T14:05:00Z")

        # Owner afternoon decisions (approvals, rejections, feedback, memory forget, Week 3 price change)
        owner_res = run_owner_script(engine, week=week, virtual_now=afternoon_ts)
        if owner_res["price_changed"]:
            sync_truth_docs(repo_root)

        # Submit approved pilots & advance/poll status
        engine.process_approved_pilots(afternoon_ts)
        for step_idx in range(6):
            engine.poll_pilots_and_notify(f"{afternoon_ts[:11]}17:{step_idx:02d}:00Z")

        # Score weekly forecast
        calls_delta = len(engine.store.list_calls()) - calls_before
        pilots_delta = len(engine.store.list_pilot_orders()) - pilots_before
        score = record_and_score_forecast(
            memory=engine.memory,
            forecast=forecasts[week],
            actual_replies=week_replies,
            actual_calls=calls_delta,
            actual_pilots=pilots_delta,
            virtual_now=afternoon_ts,
        )

        # Snapshot live scoped memory at end of simulated week
        snap_counts = engine.memory.snapshot_to(repo_root / "memory" / f"week_{week}")
        weekly_reports.append(
            {
                "week": week,
                "goal_status": goal_report.model_dump(),
                "forecast_score": score.model_dump(),
                "owner_decisions": owner_res,
                "memory_snapshot_files": snap_counts,
            }
        )

    # Restore base price in repo? No — keep post-Week-3 price OR document clearly; wait: let's keep base 1800 in YAML
    # ONLY if tests expect 1800, OR better: keep 2100.0 if Week 3 updated it, or restore 1800.0?
    # Wait: OFFER.md & product registry should match at repo head! Leaving it at 1800 vs 2100:
    # Actually, let's check: in a real sales week, if owner changed price in Week 3 to $2,100, keeping it or restoring it?
    # Keeping `sync_truth_docs` synced so `OFFER.md` and `schema-audit-pack.yaml` always match 100%!
    # Let's reconcile all figures directly from traces and SQLite store
    final_goal = engine.lead_plan_and_report(
        prospects=prospects,
        elapsed_weeks=4,
        virtual_now="2027-01-11T18:00:00Z",
    )

    traces = engine.tracer.records
    cost_by_day: dict[str, float] = defaultdict(float)
    cost_by_agent: dict[str, float] = defaultdict(float)
    tokens_by_agent: dict[str, int] = defaultdict(int)
    context_measurements: dict[str, list[int]] = defaultdict(list)

    for tr in traces:
        day = tr.virtual_now[:10]
        cost_by_day[day] += tr.cost_usd
        cost_by_agent[tr.agent_id] += tr.cost_usd
        tokens_by_agent[tr.agent_id] += tr.prompt_tokens + tr.completion_tokens
        context_measurements[tr.agent_id].append(tr.context_tokens)

    outbound_mails = engine.store.list_sandbox_mails(direction="outbound")
    inbound_mails = engine.store.list_sandbox_mails(direction="inbound")
    approvals = engine.store.list_approvals()
    calls = engine.store.list_calls()
    pilots = engine.store.list_pilot_orders()

    opted_out_ids = [
        p["prospect_id"]
        for p in prospects
        if engine.memory.get_latest_value("prospect_person", p["prospect_id"], "opted_out", False)
    ]
    opted_out_at = {
        pid: next(e.created_at for e in engine.memory.get_all_entries("prospect_person", pid) if e.key == "opted_out")
        for pid in opted_out_ids
    }
    mails_to_opted_out_after = [
        m for m in outbound_mails if m["virtual_now"] >= opted_out_at.get(m["prospect_id"], "9999")
    ]

    summary = {
        "run_id": engine.run_id,
        "prospect_teams_count": len(prospects),
        "goal_final": final_goal.model_dump(),
        "outbound_messages_sent": len(outbound_mails),
        "inbound_messages_received": len(inbound_mails),
        "approvals_total": len(approvals),
        "approvals_approved": sum(1 for a in approvals if a["status"] == "approved"),
        "approvals_rejected": sum(1 for a in approvals if a["status"] == "rejected"),
        "calls_booked": len(calls),
        "pilots_ordered": pilots,
        "opted_out_prospects": opted_out_ids,
        "mails_sent_to_opted_out_after_optout": len(mails_to_opted_out_after),
        "duplicate_outbound_keys": len(outbound_mails) - len({m["idempotency_key"] for m in outbound_mails}),
        "restart_events": restart_events,
        "trace_steps_count": len(engine.tracer.records),
        "cost_by_day_usd": {k: round(v, 6) for k, v in sorted(cost_by_day.items())},
        "cost_by_agent_usd": {k: round(v, 6) for k, v in sorted(cost_by_agent.items())},
        "total_cost_usd": round(sum(cost_by_agent.values()), 6),
        "tokens_by_agent": dict(sorted(tokens_by_agent.items())),
        "context_tokens_stats": {
            aid: {
                "min": min(vals),
                "max": max(vals),
                "mean": round(sum(vals) / len(vals), 1),
                "budget": engine.bundle.agents[aid].context_recipe.total_max_tokens,
            }
            for aid, vals in sorted(context_measurements.items())
        },
        "weekly_reports": weekly_reports,
    }
    summary_path = repo_root / "traces" / "sales_week_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    result = run_four_week_sales_cycle(root)
    print(json.dumps({k: result[k] for k in ("goal_final", "outbound_messages_sent", "calls_booked", "total_cost_usd", "mails_sent_to_opted_out_after_optout")}, indent=2))
