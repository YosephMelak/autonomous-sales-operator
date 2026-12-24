# Product Offer & Evidence Catalog

> Auto-generated from `registries/entries/products/*.yaml`. Do not hand-edit independently of the product registry.

**Owner:** Yoseph (`yoseph-owner`)  
**Currency:** USD (listed prices only; any discount requires written owner approval)

## Verified Delivery Harness (`delivery-harness` · v1.0.0 · `live`)

- **Owner:** Yoseph
- **For whom:** Engineering and operations teams (8-100 staff) with backlogged internal or client workflow tools (dispatch boards, clinic intake, client portals) needing fast, rule-verified software delivery.
- **Summary:** A Factory contract v1 dark-factory service that discovers client rules with domain personas, synthesizes a versioned Mold, builds and gates the app with an isolated holdout examiner + Z3 invariants, and runs zero-downtime blue-green change-overs.
- **Pricing:** Standard `$12,000.00` USD | Pilot `$4,500.00` USD
- **Discount Policy:** Listed price only; any discount requires written owner approval.
- **Delivery Channel:** `factory_contract_v1` (`Verified Delivery Harness Front Door`; tools: `describe, submit_order, order_status, deliver`)
- **Capacity & Lead Time:** Up to `4` concurrent pilots, `5` simulated days typical lead time.

### What It Delivers

- Structured multi-wave discovery with logged Q&A transcripts (conversations/)
- Versioned MOLD.yaml & MOLD.md mapping every rule to source citations
- Isolated holdout examiner checks, Z3 invariant proofs, and mutation gate
- Idempotent Factory contract v1 Front Door (describe, submit_order, order_status, deliver)
- Blue-green zero-downtime change-over for post-launch rule changes

### Proven Capabilities & Backing Evidence

- **`dh-factory-v1-idempotency`**: Exposes Factory contract v1 tools (describe, submit_order, order_status, deliver) with per-(product_id, request_id) locking and SQLite idempotency. *(Evidence: [`evidence/week2/factory_contract_v1.md`](evidence/week2/factory_contract_v1.md); Week 2 ref: `delivery-harness:src/harness/front_door/handler.py,models.py`; measured `2026-12-19`)*
- **`dh-discovery-mold-trace`**: Runs bounded two-wave discovery (<=500 chars, <=60 questions) and verifies cited turns against conversation logs. *(Evidence: [`evidence/week2/architecture_and_gate.md`](evidence/week2/architecture_and_gate.md); Week 2 ref: `delivery-harness:MOLD_TRACE.md,src/harness/discovery/mold.py`; measured `2026-12-19`)*
- **`dh-holdout-z3-gate`**: Enforces an isolated holdout examiner gate with 100% rule coverage, Z3 SMT invariants, and mutation testing (3/5 mutants killed on Larkspur v1 & v3). *(Evidence: [`evidence/week2/friday_results_and_claims.md`](evidence/week2/friday_results_and_claims.md); Week 2 ref: `delivery-harness:CLAIMS.md,evidence/checks/gates/larkspur-pantry-01a28f38-0c68-768d-bd0d-07a0f3282335_v3.json`; measured `2026-12-19`)*
- **`dh-friday-benchmark`**: Achieved Sim Hours score 79 (above_average; no-app baseline 46) on Larkspur Pantry with safety 100, exactly_once 100 (312/312), availability 100 (311/312), and non-disruptive v2 failure isolation. *(Evidence: [`evidence/week2/friday_results_and_claims.md`](evidence/week2/friday_results_and_claims.md); Week 2 ref: `delivery-harness:RESULTS.md,RELEASES.md`; measured `2026-12-19`)*

### What It Does NOT Do (Explicit Non-Capabilities)

- Does not build native iOS or Android mobile applications.
- Does not modify listed pricing or approve discounts autonomously.
- Does not guarantee 100% discovery of undisclosed hidden rules without follow-up questioning (Larkspur scored discovery 71, 5/7).

### Approved Objection Responses

- **`security_and_testing`:** Every build passes an isolated holdout examiner that cannot read builder code, plus Z3 invariant checks and mutation testing before traffic switches. *(Backed by `dh-holdout-z3-gate`)*
- **`downtime_on_changes`:** Change orders build beside the running v1 service and swap traffic only after passing the holdout gate and /health check; failed v2 builds leave v1 serving uninterrupted. *(Backed by `dh-friday-benchmark`)*
- **`idempotency_and_retries`:** Duplicate deliveries with the same (product_id, request_id) are serialized under lock and return the cached SQLite response with zero repeated side effects. *(Backed by `dh-factory-v1-idempotency`)*

## Schema & Invariant Audit Pack (`schema-audit-pack` · v1.0.0 · `live`)

- **Owner:** Yoseph
- **For whom:** Small engineering and compliance teams wanting mathematical proof of pricing, refund, and threshold invariants without replacing their existing deployment stack.
- **Summary:** A lightweight pre-build verification engagement that turns a team's written business policies into holdout rule coverage matrices, Z3 SMT boundary proofs, and mutation-tested regression checks before software ships.
- **Pricing:** Standard `$4,800.00` USD | Pilot `$2,100.00` USD
- **Discount Policy:** Listed price only; any discount requires written owner approval.
- **Delivery Channel:** `audit_contract_v1` (`Audit Pack Intake Service`; tools: `describe, submit_order, order_status`)
- **Capacity & Lead Time:** Up to `6` concurrent pilots, `3` simulated days typical lead time.

### What It Delivers

- Rule-to-check coverage matrix for all stated policy rules
- Z3 SMT invariant model verifying threshold and conservation bounds
- Mutation test report quantifying bug-detection strength

### Proven Capabilities & Backing Evidence

- **`sap-rule-coverage`**: Maps every numbered business rule to executable holdout checks and blocks release below 100% rule coverage. *(Evidence: [`evidence/audit_pack_spec.md`](evidence/audit_pack_spec.md); Week 2 ref: `delivery-harness:src/harness/examiner/gate.py`; measured `2026-12-19`)*
- **`sap-z3-invariants`**: Uses Z3 SMT proofs to verify boundary thresholds, refund caps, and proration conservation across policy states. *(Evidence: [`evidence/week2/architecture_and_gate.md`](evidence/week2/architecture_and_gate.md); Week 2 ref: `delivery-harness:DESIGN.md`; measured `2026-12-19`)*
- **`sap-mutation-testing`**: Runs targeted mutation tests to measure holdout suite strength (verified at 3/5 killed mutants on Larkspur v1 & v3). *(Evidence: [`evidence/week2/friday_results_and_claims.md`](evidence/week2/friday_results_and_claims.md); Week 2 ref: `delivery-harness:CLAIMS.md`; measured `2026-12-19`)*

### What It Does NOT Do (Explicit Non-Capabilities)

- Does not build, deploy, or host production web applications.
- Does not build native iOS or Android mobile applications.
- Does not grant custom pricing or SLA changes without owner approval.

### Approved Objection Responses

- **`no_stack_replacement`:** The Audit Pack delivers standalone rule matrices, Z3 invariant checks, and mutation reports without replacing your hosting or CI stack. *(Backed by `sap-rule-coverage`, `sap-z3-invariants`)*
