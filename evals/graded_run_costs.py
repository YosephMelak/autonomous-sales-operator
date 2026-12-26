"""Adds up the model cost of each graded run per agent and per simulated day, and checks the sum against the run's own total.

The run traces stay on the author's computer (`workdir/` is not in Git), so the figures of every call are kept in
evidence/graded_run_costs.json. Without the traces this script adds up and checks that file again.
Run: .venv/Scripts/python.exe evals/graded_run_costs.py
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SAVED, DATA = ROOT / "evidence" / "graded_run_costs.json", ROOT / "workdir" / "simhours"
PRICES = ROOT / "evidence" / "graded_run_6_price_path.json"
RUNS = {1: "01a2ad71", 2: "01a2ae0b", 3: "01a2ae8d", 4: "01a2b0ac", 5: "01a2b25c", 6: "01a2b29e"}


def lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def collect(short: str) -> dict[str, Any]:
    """The simulated day of a call is the day of the last event that the market had delivered when the call ended."""
    trace = next((DATA / "runs").glob(f"{short}*_trace.jsonl"))
    record = lines(next((DATA / "recordings").glob(f"{short}*.jsonl")))
    start = datetime.fromisoformat(next(r for r in record if r["what"] == "start_session")["data"]["virtual_now"])
    clock = [(r["at"], (datetime.fromisoformat(r["data"]["virtual_now"]) - start).days) for r in record if r["what"] == "deliver"]
    calls = [{"agent": r["agent"], "day": max((d for at, d in clock if at <= r["at"]), default=0), "model": r["model"],
              "tokens_in": r["prompt_tokens"], "tokens_out": r["completion_tokens"], "usd": r["cost_usd"]}
             for r in lines(trace) if r["action"] == "model_answer"]
    with sqlite3.connect(f"file:{trace.with_name(trace.name.replace('_trace.jsonl', '.db')).as_posix()}?mode=ro", uri=True) as db:
        total = json.loads(db.execute("SELECT value FROM facts WHERE name = 'spent_usd'").fetchone()[0])
    return {"run": short, "total_the_agent_kept": total, "calls": calls}


def price_path(short: str) -> list[dict[str, Any]]:
    """Which prices each prompt held, and the steps that changed or used a price."""
    out = []
    for n, r in enumerate(lines(next((DATA / "runs").glob(f"{short}*_trace.jsonl")))):
        seen = next((v for k, v in (r.get("context") or {}).items() if k in {"Current prices (the only ones allowed)", "Current prices", "Prices now"}), None)
        args = r.get("arguments") or {}
        used = {k: args[k] for k in ("min_price_cents", "price_cents", "amount") if k in args}
        if seen is not None or used or r["action"] in {"learned", "owner_change_applied"}:
            out.append({"trace_line": n + 1, "agent": r["agent"], "action": r["action"], "tool": r.get("tool"), "event": r.get("event"),
                        "prices_in_prompt": seen, "prices_stored": r.get("prices"), "price_used": used or None})
    return out


def main() -> None:
    if (DATA / "runs").exists():
        PRICES.write_text("[\n" + ",\n".join(json.dumps(x) for x in price_path(RUNS[6])) + "\n]\n", encoding="utf-8")
        SAVED.write_text(json.dumps({n: collect(s) for n, s in RUNS.items()}, indent=0) + "\n", encoding="utf-8")
    for n, run in json.loads(SAVED.read_text(encoding="utf-8")).items():
        agents: dict[str, list[dict[str, Any]]] = defaultdict(list)
        days: dict[int, float] = defaultdict(float)
        for c in run["calls"]:
            agents[c["agent"]].append(c)
            days[c["day"]] += c["usd"]
        total = sum(days.values())
        print(f"\nRun {n} ({run['run']}): {len(run['calls'])} calls, ${total:.6f}; total kept by the agent ${run['total_the_agent_kept']:.6f}; "
              f"{'equal' if (rest := run['total_the_agent_kept'] - total) < 1e-6 else f'${rest:.6f} went to model tries that gave no usable answer; the trace names no agent for them'}")
        for name, cs in sorted(agents.items(), key=lambda x: -sum(c["usd"] for c in x[1])):
            sizes = [c["tokens_in"] for c in cs]
            print(f"  {name:13}{len(cs):4} calls  ${sum(c['usd'] for c in cs):.6f}  prompt tokens min {min(sizes)}, mean {sum(sizes) // len(sizes)}, max {max(sizes)}")
        print("  per day: " + ", ".join(f"{d}: ${v:.6f}" for d, v in sorted(days.items())))


if __name__ == "__main__":
    main()
