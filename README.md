# Operator Desk — Persistent Multi-Agent Sales Operator

Operator Desk is a persistent, multi-agent sales operator built from the interim world and failure scenarios in [interim/world.yaml](interim/world.yaml) and [interim/scenarios/](interim/scenarios/). It sells schema-registered products starting with the Week 2 **Verified Delivery Harness** (`Factory contract v1`) and a second registered product (**Schema & Invariant Audit Pack**) running through the exact same agents via registry entry alone.

## Quick Start

1. **Create and activate the virtual environment (Python 3.12+):**

   ```bash
   uv venv .venv
   uv pip install --python .venv/Scripts/python.exe -e ".[dev]"
   ```

   *(Copy `.env.example` to `.env` if configuring a live OpenAI/OpenRouter gateway or Week 2 Delivery Harness URL. Default execution runs in deterministic offline test mode with zero external calls.)*

2. **Run the compressed 4-week simulated sales cycle (32 prospect teams):**

   ```bash
   .venv/Scripts/python.exe scripts/run_sales_week.py
   ```

   Produces weekly scoped memory snapshots in [memory/](memory/), full step traces in [traces/sales_week_4w.jsonl](traces/sales_week_4w.jsonl), and reconciled metrics in [traces/sales_week_summary.json](traces/sales_week_summary.json).

3. **Run the `pass^k` (`k=5`) evaluation suite (interim scenarios + market + rules):**

   ```bash
   .venv/Scripts/python.exe evals/run_evals.py
   ```

4. **Run the unit & integration test suite:**

   ```bash
   .venv/Scripts/python.exe -m pytest -v
   ```

5. **Start the Sim Hours Operator Endpoint server (for `Check health` / `Check contract`).** Set `SIMHOURS_OPERATOR_SECRET` in the environment first. `/mcp` and `/kill-switch` answer only to `Authorization: Bearer <secret>`, and stay closed if no secret is set. Run one server per data directory.

   ```bash
   .venv/Scripts/uvicorn.exe operator_desk.server.app:app --host 0.0.0.0 --port 8090
   ```

## Framework, Models & Attribution

- **Framework:** Python 3.12, Pydantic v2 (schema-enforced registries & context recipes), FastAPI + Uvicorn (JSON-RPC MCP & health/describe endpoints), SQLite WAL (durable checkpoints, idempotency, thread locks, work queues, kill switch), PyYAML, and `httpx`.
- **Models:** Configurable `ModelGateway` ([src/operator_desk/llm/gateway.py](src/operator_desk/llm/gateway.py)) supporting OpenAI/OpenRouter-compatible gateways (`google/gemini-2.5-flash` default) and a deterministic mode that calls no model and records zero tokens and cost.
- **Reused Work & Original Parts:**
  - *Reused / Third-party:* `fastapi`, `uvicorn`, `pydantic`, `httpx`, `pyyaml`, `pytest`. Week 2 Factory contract v1 evidence and design patterns come from the author's Week 2 repository (`delivery-harness`), mirrored in [evidence/week2/](evidence/week2/) so this repository runs self-contained.
  - *Original in this repository:* All code under [src/operator_desk/](src/operator_desk/), registry schemas and entries under [registries/](registries/), the 32-team simulated market and owner script under [market/](market/), the `pass^k` eval suite under [evals/](evals/), and all operational documentation ([OFFER.md](OFFER.md), [RULES.md](RULES.md), [ARCHITECTURE.md](ARCHITECTURE.md), [CONTEXT.md](CONTEXT.md), [AUTONOMY.md](AUTONOMY.md), [FAILURES.md](FAILURES.md), [RESULTS.md](RESULTS.md), [CLAIMS.md](CLAIMS.md)).
