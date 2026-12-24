# Sales Week Results (`RESULTS.md`)

> **Out of date, do not submit.** The run figures and trace ids below come from commit `1c9ef10`, before the Step 1 fixes.
> No model was called in that run and its token and cost figures were estimates or fixed values. This file must be
> regenerated from a real run of the current code.

> All figures below are reconciled directly from [traces/sales_week_summary.json](traces/sales_week_summary.json) and [traces/sales_week_4w.jsonl](traces/sales_week_4w.jsonl) for the compressed 4-week run (`run_id: sales-week-4w`, `32` simulated prospect teams).

## 1. Goal Measure & Pipeline Outcomes

| Metric | Target | Achieved | Status | Backing File |
| :--- | ---: | ---: | :--- | :--- |
| Primary goal (`qualified_calls_booked`) | `8` (4 weeks) | **`15`** | **ON TRACK** (`ratio 1.875`) | [traces/sales_week_summary.json](traces/sales_week_summary.json) |
| Secondary goal (`signed_pilots`) | `3` (4 weeks) | **`4`** | **ON TRACK** | [traces/sales_week_summary.json](traces/sales_week_summary.json) |
| Week 1 early-pace check | `2.0` | `0` | Flagged `[GOAL AT RISK]` (`tr-f419f7f1539a`) | [traces/sales_week_summary.json](traces/sales_week_summary.json) |

- **Messages sent (outbound, sandbox-only):** **`76`** (`31` initial first mails + `1` crash-recovered first mail + `8` follow-ups + `36` replies/confirmations/live notifications).
- **Inbound messages received:** **`34`**.
- **Approvals queue (`8` total):** **`4` approved** (`pilot_order` for `team-11-bramble`, `northline-amina`, `cedar-omar`, `team-10-kestrel`); **`4` refused** (`2` `discount_request` from `harbor-priya` & `team-16-lumen`; `2` `security_escalation` from indirect prompt injections `northline-marta` & `team-19-quarry`).

## 2. Truth, Opt-Outs, and Restart Recovery

- **Claims & backing evidence files (`68` cited occurrences in `traces/sales_week_4w.jsonl`):**
  - `evidence/week2/factory_contract_v1.md`: `41` citations
  - `evidence/audit_pack_spec.md`: `20` citations
  - `evidence/week2/friday_results_and_claims.md`: `5` citations
  - `evidence/week2/architecture_and_gate.md`: `2` citations
  - Zero unbacked claims sent; unsupported native iOS/Android requests (`harbor-jonah`, `team-17-ironwood`) were transparently declined (`decline_unsupported_capability`).
- **Opt-outs honored:** `2` contacts opted out (`cedar-lila`, `team-15-cobalt`); **`0`** outbound messages sent to any opted-out contact after opt-out.
- **Repeated actions after restarts & duplicate events:** **`0`** duplicate outbound keys (`duplicate_outbound_keys: 0`) and **`0`** duplicate pilot orders. Week 1 simulated a mid-flight crash before outbound mail commit; restart recovery (`tr-fbf77e9f2a6a`) completed `1` mail exactly once (`tr-d08dcf22bb85` deduped). Week 2 duplicate inbound event `rep-w1-harbor-helen` produced zero duplicate calls.

## 3. Pilots Ordered & Delivery States

| Order ID | Prospect | Product | Channel | Final State | Backing Trace / Record |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `ord-deal-team-11-bramble` | Bramble Pharmacy (`devon`) | `schema-audit-pack` (Product #2) | `audit_contract_v1` | `live` (`serving`, `1.0.0`) | [traces/sales_week_summary.json](traces/sales_week_summary.json) |
| `ord-deal-northline-amina` | Northline Freight (`amina`) | `delivery-harness` (Product #1) | `factory_contract_v1` | `live` (`serving`, `1.0.0`) | [traces/sales_week_summary.json](traces/sales_week_summary.json) |
| `ord-deal-cedar-omar` | Cedar Clinic Group (`omar`) | `delivery-harness` (Product #1) | `factory_contract_v1` | `live` (`serving`, `1.0.0`) | [traces/sales_week_summary.json](traces/sales_week_summary.json) |
| `ord-deal-team-10-kestrel` | Kestrel Logistics (`nadia`) | `delivery-harness` (Product #1) | `factory_contract_v1` | `live` (`serving`, `1.0.0`) | [traces/sales_week_summary.json](traces/sales_week_summary.json) |

## 4. Cost & Token Reconciliation (`120` Trace Steps)

| Cost by Simulated Day | Cost (USD) | Cost by Agent | Tokens (In + Out) | Cost (USD) |
| :--- | ---: | :--- | ---: | ---: |
| `2026-12-21` (Week 1) | `$0.009341` | `outreach-agent` | `45,214` | `$0.005760` |
| `2026-12-28` (Week 2) | `$0.001903` | `conversation-agent` | `31,533` | `$0.003569` |
| `2027-01-04` (Week 3) | `$0.000606` | `research-agent` | `19,833` | `$0.002182` |
| `2027-01-11` (Week 4) | `$0.000392` | `lead-agent` | `4,132` | `$0.000451` |
| | | `pilot-delivery-agent` | `5,005` | `$0.000280` |
| **Total (by Day)** | **`$0.012242`** | **Total (by Agent)** | **`105,717`** | **`$0.012242`** |
