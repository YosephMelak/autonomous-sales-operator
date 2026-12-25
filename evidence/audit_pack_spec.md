# Schema & Invariant Audit Pack — Product Specification & Evidence

- **Product ID:** `schema-audit-pack`
- **Owner:** Yoseph, the business owner
- **Price:** see [the product entry](../registries/entries/products/schema-audit-pack.yaml), the only place a price lives
- **Delivery Channel:** `audit_contract_v1` (async specification & invariant audit workflow)

## Capabilities from Week 2

The files named below are in the Week 2 repository. Only the files in [week2/](week2/) are copied here, so these three points cannot be checked from this repository alone.

1. **Automated Holdout Rule Coverage Check:** Verifies every numbered business rule maps to executable checks (`evidence/week2/src/harness/examiner/gate.py`, `evidence/week2/RESULTS.md`).
2. **Z3 SMT Financial & Boundary Invariant Proofs:** Proves threshold boundaries, discount/refund caps, and proration conservation mathematically (`evidence/week2/DESIGN.md`, `evidence/week2/CLAIMS.md`).
3. **Mutation Testing Against Planted Regressions:** Seeds targeted logic mutations and measures kill rate (`evidence/week2/CLAIMS.md`, `evidence/week2/RESULTS.md`).

## Explicit Non-Capabilities (What It Does Not Do)

- Does **not** deploy or host production web applications (for full build + blue-green deployment, use `delivery-harness`).
- Does **not** build native iOS or Android mobile apps.
- Does **not** grant custom discounts or alter SLA terms without written owner approval.
