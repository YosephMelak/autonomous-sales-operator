# Operator Desk — Persistent Multi-Agent Sales Operator

Operator Desk is a persistent, multi-agent sales operator built from the interim world and failure scenarios in [interim/world.yaml](interim/world.yaml) and [interim/scenarios/](interim/scenarios/). It sells schema-registered products starting with the Week 2 **Verified Delivery Harness** (`Factory contract v1`) and a second registered product (**Schema & Invariant Audit Pack**) running through the exact same agents via registry entry alone.

## Results

Scores of the six graded runs on the Sim Hours market. The two best runs count.

| Run | 1 | 2 | 3 | 4 | 5 | 6 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Score (no app: 39) | 54 | 86 | 79 | 86 | **100** | **100** |

Runs 5 and 6 used the same code and cost $0.07 and $0.08 for models. All six runs used the same simulated market, and we fixed the agent between them, so 100 does not predict the result with new people. Details: [RESULTS.md](RESULTS.md), [FAILURES.md](FAILURES.md) and the known gaps in [CLAIMS.md](CLAIMS.md).

## Two Systems in This Repository

- **Market agent** ([src/operator_desk/simhours/](src/operator_desk/simhours/)): works with a live model on the Sim Hours market. It made the graded scores above.
- **Registry engine** ([src/operator_desk/runtime/](src/operator_desk/runtime/)): runs the compressed 4-week sales week from the registries, with fixed logic and no model. It tests the machinery, not selling skill.

[ARCHITECTURE.md](ARCHITECTURE.md) describes both.

## Quick Start

You need Python 3.12 or newer, `git` and [`uv`](https://docs.astral.sh/uv/). The commands are for Windows. On Mac and Linux, write `.venv/bin/python` instead of `.venv/Scripts/python.exe`.

1. **Get the code and create the virtual environment:**

   ```bash
   git clone https://github.com/YosephMelak/autonomous-sales-operator.git
   cd autonomous-sales-operator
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

   Steps 2 and 3 take about 20 seconds each. They write their results again, so Git shows many changed files. That is normal. To go back to the saved results: `git restore memory traces evals`.

4. **Run the unit & integration test suite:**

   ```bash
   .venv/Scripts/python.exe -m pytest -v
   ```

   There are 1,099 tests, and the full run can take half an hour or more. For a quick check of the registry engine, run only `tests/test_operator_desk.py`.

5. **Connect to Sim Hours (Operator contract v1).** Relay needs no public address. Register an endpoint with contract `operator@1.0.0` and transport Relay, put the key in `.env` as `SIMHOURS_RELAY_KEY=...`, then keep this running:

   ```bash
   .venv/Scripts/python.exe -m operator_desk.simhours.relay
   ```

   With `OPERATOR_LLM_MODE=live` the **market agent** sells; otherwise it runs in observe-only mode and takes no sales action. Tools and events are recorded under `workdir/simhours/recordings/`, and each run's trace is `runs/<run>_trace.jsonl` in the same data folder. Run one copy at a time.

   For HTTPS instead, set `SIMHOURS_SIGNING_SECRET` and serve `operator_desk.server.app:app` with uvicorn. `/mcp` accepts only requests with a valid Standard Webhooks signature. `/kill-switch` needs `Authorization: Bearer <SIMHOURS_OPERATOR_SECRET>`.

6. **Practise with the live model on a made-up market** (about $0.03 a week; needs the model settings in `.env`):

   ```bash
   .venv/Scripts/python.exe -m evals.market_rehearsal 0.06 extra
   ```

   Leave out `extra` for the usual seven people.

## Framework, Models & Attribution

- **AI help:** Built with the help of AI coding assistants. I made the decisions and checked the results.
- **Framework:** Python 3.12, Pydantic v2 (schema-enforced registries & context recipes), FastAPI + Uvicorn (JSON-RPC MCP & health/describe endpoints), SQLite WAL (durable checkpoints, idempotency, thread locks, work queues, kill switch), PyYAML, and `httpx`.
- **Models:** Configurable `ModelGateway` ([src/operator_desk/llm/gateway.py](src/operator_desk/llm/gateway.py)) supporting OpenAI/OpenRouter-compatible gateways (`google/gemini-2.5-flash` default) and a deterministic mode that calls no model and records zero tokens and cost. The market agent uses `deepseek/deepseek-v4.1-flash-1214` with `openai/gpt-6-luna` as backup, through OpenRouter ([llm.py](src/operator_desk/simhours/llm.py)); the choice is measured in [evals/model_comparison.json](evals/model_comparison.json).
- **Reused Work & Original Parts:**
  - *Reused / Third-party:* `fastapi`, `uvicorn`, `pydantic`, `httpx`, `pyyaml`, `pytest`. Week 2 Factory contract v1 evidence and design patterns come from the author's Week 2 repository (`delivery-harness`), mirrored in [evidence/week2/](evidence/week2/) so this repository runs self-contained. The relay and MCP client in [src/operator_desk/simhours/](src/operator_desk/simhours/) are rewritten from the author's Week 2 relay client.
  - *Original in this repository:* All code under [src/operator_desk/](src/operator_desk/), registry schemas and entries under [registries/](registries/), the 32-team simulated market and owner script under [market/](market/), the `pass^k` eval suite under [evals/](evals/), and all operational documentation ([OFFER.md](OFFER.md), [RULES.md](RULES.md), [ARCHITECTURE.md](ARCHITECTURE.md), [CONTEXT.md](CONTEXT.md), [AUTONOMY.md](AUTONOMY.md), [FAILURES.md](FAILURES.md), [RESULTS.md](RESULTS.md), [CLAIMS.md](CLAIMS.md)).
