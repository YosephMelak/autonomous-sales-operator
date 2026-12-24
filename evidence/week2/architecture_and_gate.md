# Week 2 Verified Delivery Harness — Architecture, Gate & Blue-Green Evidence

- **Source Repository:** `https://github.com/YosephMelak/delivery-harness`
- **Holdout Checks Repository:** `https://github.com/YosephMelak/checks-repo`
- **Source Files Referenced:** `README.md`, `DESIGN.md`, `src/harness/front_door/handler.py`, `src/harness/examiner/gate.py`, `src/harness/deployer/blue_green.py`

## Verified Capabilities

1. **Factory Contract v1 Front Door (`src/harness/front_door/handler.py`, `models.py`):**
   - Exposes `describe`, `submit_order`, `order_status`, and `deliver` over HTTP/HTTPS JSON-RPC MCP (and outbound relay).
   - Verifies `Authorization: Bearer <secret>` and `X-SimHours-Signature` (HMAC-SHA256).
   - Persists orders idempotently by `order_id` in SQLite (`front_door.db`), returning `< 10 s` while running builds asynchronously.
   - Executes `deliver` with per-`(product_id, request_id)` `asyncio.Lock` single-flight locking + cached SQLite responses so duplicate `request_id` calls return the stored result with zero repeated side effects.

2. **Two-Wave Discovery & Mold Traceability (`src/harness/world_client/client.py`, `src/harness/discovery/mold.py`, `MOLD_TRACE.md`):**
   - Enforces `ask_person` bounds (`<= 500` chars, `<= 60` questions per order) and logs every Q&A turn to `conversations/`.
   - Synthesizes versioned `MOLD.yaml` + `MOLD.md` with `source_citation`, `decision_reason`, `is_default`, and `ServiceSpec.response_shape`.
   - `validate_mold_against_conversation` verifies cited turns exist and match the logged persona.

3. **Isolated Holdout Examiner, Z3 Invariants & Mutation Gate (`src/harness/examiner/gate.py`, `examiner.py`):**
   - Examiner generates holdout checks from the Mold without reading builder code, writing to sibling `checks-repo`.
   - Gate requires 100% rule-to-check coverage, `pass^k` repeated checks for money-moving logic, Z3 SMT invariant proofs, mutation testing, and practice-service reset verification before release.

4. **Blue-Green Zero-Downtime Change-Over (`src/harness/deployer/blue_green.py`, `DESIGN.md`):**
   - Builds `kind: change` (`v2`/`v3`) beside the live `v1` slot; swaps traffic only after the new version passes the gate and `/health`.
   - Failed change builds leave `v1` serving uninterrupted (`halden-trail` `v2` and `larkspur-pantry` `v2` failures both kept `v1` live).

## Explicit Non-Capabilities

- Does **not** build native iOS or Android mobile apps.
- Does **not** change contract prices or grant discounts without owner approval.
- Does **not** guarantee 100% outcome accuracy on un-disclosed hidden requirements (Friday Larkspur run scored `outcomes: 50`, `discovery: 71` with 2/7 hidden rules missed; disclosed in `CLAIMS.md`).
