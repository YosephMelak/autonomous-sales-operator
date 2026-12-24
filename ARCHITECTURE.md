# Operator Desk — System Architecture

> Baseline provenance: designed directly from [interim/world.yaml](interim/world.yaml) and the 7 failure scenarios in [interim/scenarios/](interim/scenarios/).

## 1. Agents, Roles, and Tools

Operator Desk separates planning, research, outbound messaging, reply handling, and pilot delivery across **1 lead agent** and **4 specialist agents**, each declared as a schema-validated record in [registries/entries/agents/](registries/entries/agents/):

| Agent (`id`) | Kind | Role | Core Tools | Memory Read / Write |
| :--- | :--- | :--- | :--- | :--- |
| `lead-agent` | Lead | Daily planner, goal & pace tracker (`GOAL AT RISK` alerts), forecast scorer, owner reporter | `read_pipeline_summary`, `enqueue_research_job`, `compute_goal_status`, `record_forecast`, `score_outcome`, `post_owner_report` | Read: `system_work`, `business` / Write: `system_work` |
| `research-agent` | Specialist | Reads prospect profile & opt-out state, matches live product from registry, emits canonical `ResearchBriefV2` | `read_market_profile`, `read_prospect_memory`, `match_product_from_registry`, `write_research_brief` | Read: `prospect_person`, `business` / Write: `prospect_person`, `system_work` |
| `outreach-agent` | Specialist | Validates brief v2, re-verifies company need & opt-out from SSOT, runs policy gate, sends idempotently | `read_research_brief`, `verify_product_evidence`, `check_policy_gate`, `send_sandbox_email`, `record_work_sent` | Read: `prospect_person`, `system_work`, `business` / Write: `prospect_person`, `system_work` |
| `conversation-agent` | Specialist | Acquires per-thread lock, defends against prompt injection, handles opt-outs/objections, books calls, queues pilot/discount approvals | `acquire_thread_lock`, `scan_prompt_injection`, `update_prospect_memory`, `book_sandbox_call`, `enqueue_owner_approval`, `send_sandbox_reply` | Read: `prospect_person`, `system_work`, `business` / Write: `prospect_person`, `system_work` |
| `pilot-delivery-agent` | Specialist | Verifies owner approval, submits idempotent pilot orders (`Factory contract v1` / `Audit contract v1`), polls `order_status`, notifies customer | `verify_owner_approval`, `delivery_submit_order`, `delivery_order_status`, `send_sandbox_reply` | Read: `prospect_person`, `system_work`, `business` / Write: `prospect_person`, `system_work` |

## 2. Work Movement (Interim World Mapping)

```text
[owner-rules + product-registry + agent-registry] ──▶ ContextAssembler (reads AgentRecord.context_recipe)
                                                             │
lead-agent ──▶ pipeline_queue ──▶ research-agent ──▶ outreach_queue ──▶ outreach-agent (PolicyEngine) ──▶ mail_sandbox
                                                                                                             │
owner-console (approvals_queue) ◀── conversation-agent (thread lock + injection guard) ◀── inbound replies ──┘
       │
       └──(approved)──▶ pilot-delivery-agent ──▶ DeliveryChannelClient (Factory contract v1 / Audit contract v1)
```

1. **Planning & Research:** `lead-agent` plans against the owner's goal (`qualified_calls_booked >= 8` in 4 weeks) and enqueues deduplicated jobs on `pipeline_queue`. `research-agent` claims **1 job at a time**, checks `prospect_person` opt-out state, matches the best live product (`delivery-harness` or `schema-audit-pack`), and writes a canonical `ResearchBriefV2` to `outreach_queue`.
2. **Policy-Gated Outreach:** `outreach-agent` validates `ResearchBriefV2`, re-reads `company_need`, price, evidence, and `opted_out` from single-source stores, checks `PolicyEngine`, checkpoints before sending, and delivers to `mail_sandbox`.
3. **Replies & Approvals:** `conversation-agent` acquires a SQLite per-thread lock (`thread:<prospect_id>:<person_id>`), records the reply in `prospect_person` memory, scans for indirect prompt injections, and either answers with verified evidence, marks `opted_out`, books a call (`act_and_tell_owner`), or queues discounts/pilots onto `approvals_queue` (`wait_for_owner_approval`).
4. **Pilot Delivery:** Once Yoseph approves on `approvals_queue`, `pilot-delivery-agent` dispatches `submit_order` idempotently by `deal_id`, polls `order_status` on heartbeat, and notifies the customer when `live`.

## 3. One Agent vs. Several: Design Choice & Measured Effect

In [interim/world.yaml](interim/world.yaml), outbound drafting (`outreach-agent`) and sending (`sender-agent`) were modeled as two separate workers linked by `outreach-drafts`. In the built system, we **merged drafting and sending into one `outreach-agent`** while keeping `research`, `conversation`, and `pilot-delivery` separate:

- **Why 1 combined `outreach-agent`:** Splitting draft and send introduced an extra serialized queue boundary (`outreach-drafts`) where stale prices, swapped brief fields (`wrong-company-on-the-brief`), or mislabelled tags (`left-alone-still-mailed`) could drift between drafting and sending. Keeping draft + policy check + idempotent send in one atomic turn lets `outreach-agent` re-verify single-source registries right before dispatch.
- **Why separate `research`, `conversation`, and `pilot-delivery`:** Research needs catalog profiles (not reply threads), conversation needs pinned commitments and injection defense (not full market lists), and pilot delivery needs strict owner-approval gating and `submit_order` idempotency.
- **Measured effect (`evals/pass_k_results.json`, 5 trials × 10 leads):** Combining draft + send into 1 agent reduced total context tokens per 10 leads from **`18,262.0`** (`31.0` steps, `4,379.79 ms`) to **`14,062.0`** (`21.0` steps, `4,300.61 ms`) — a **`23.0%` token reduction** with zero extra queue-handoff drift.

## 4. Persistence, Recovery, and Policy Tiers

- **Checkpoints & Exactly-Once Execution ([src/operator_desk/persistence/checkpoints.py](src/operator_desk/persistence/checkpoints.py)):** SQLite WAL stores `checkpoints` (`thread_id`, `last_step_id`, `in_flight_op_id`), `idempotency_records`, `job_locks`, `work_queue`, and `kill_switch`. Claiming `limit=1` job at a time prevents stranding queued items on crash. On restart, `recover_in_flight()` replays interrupted operations using deterministic idempotency keys (`first:<prospect>:<person>`, `pilot_submit_order:<deal_id>`) so zero duplicate mails or pilot orders occur.
- **Four Policy Tiers ([src/operator_desk/policy/engine.py](src/operator_desk/policy/engine.py)):** Every consequential action passes `PolicyEngine.evaluate()` before execution: `act`, `act_and_tell_owner`, `wait_for_owner_approval` (pilots, discounts, new templates, >`$25`/day spend), or `never` (opted-out contacts, unbacked claims, non-sandbox targets, kill switch engaged).

## 5. Registry-Driven Extensibility (Zero Code Changes)

- **Adding a product:** Drop a schema-valid YAML into `registries/entries/products/` (e.g., `schema-audit-pack.yaml`). `research-agent`, `outreach-agent`, `conversation-agent`, and `pilot-delivery-agent` route, quote, verify evidence, and submit pilots for it with **zero code edits**.
- **Changing an owner rule or price:** Edit `registries/entries/owner.yaml` or a product YAML and call `reload_registries(virtual_now)` (synced automatically to `OFFER.md` and `RULES.md`). Every subsequent context build and policy check enforces the new rule/price from that exact timestamp.
- **Adding a specialist agent:** Add a YAML record under `registries/entries/agents/` satisfying `agent.schema.yaml` (including `context_recipe`). `ContextAssembler` reads the recipe directly from the record.
