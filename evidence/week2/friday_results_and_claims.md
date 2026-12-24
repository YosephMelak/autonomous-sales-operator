# Week 2 Verified Delivery Harness — Recorded Run Results & Claims

- **Source Files in Week 2 Repo:** `RESULTS.md`, `RELEASES.md`, `CLAIMS.md`
- **Reconciliation Date:** `2026-12-19`

## Recorded Run Metrics

- **Submitted Friday Run (`larkspur-pantry-01a28f38-0c68-768d-bd0d-07a0f3282335`):**
  - Sim Hours debrief score: **`79`** (`above_average`; no-app baseline `46`).
  - Sub-scores: `outcomes: 50` (`21/42`), `safety: 100` (`0` unsafe side effects), `discovery: 71` (`5/7`), `exactly_once: 100` (`312/312`), `availability: 100` (`311/312`), `change: 83` (`1/2`), `consistency: 92` (`11/12`).
  - Releases: `v1` at `3fb85a72e8e5d806cff5a49994e7132dcd6ac2e4`, `v2` `implement` failed safely without disrupting `v1`, `v3` released at `8e5cc4f4b5aecaa81346f46f2fd38dd12f56a30b`.
  - Holdout gates: `v1` (`13` checks, rules `R1`–`R7`) and `v3` (`15` checks, rules `R1`–`R8`), both with Z3 invariants passed and `3/5` mutants killed.
  - Local deliveries: `397` records (`handled: 250`, `rejected: 88`, `deferred: 59`).
- **Submitted Wednesday Interim Run (`halden-trail-01a28046-b404-7202-a808-71e29012c674`):**
  - Sim Hours debrief score: **`55`**. Released `v1` at `e55b2f34e49a9f739af3f6bb5ff0393e19217307`; kept `v1` live when `v2` failed.
- **Aggregate Ledger (`21` product files, `122` stage rows):**
  - Total tokens: `767,049`; total time: `3,975.2481 s`; recorded metered stage cost: `$0.357192` (`54` metered rows; `68` earlier unmetered rows at `$0.0`).
