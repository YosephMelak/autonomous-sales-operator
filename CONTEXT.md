# Context Architecture & Scoped Memory

> **Out of date, do not submit.** The run figures and trace ids below come from commit `1c9ef10`, before the Step 1 fixes.
> No model was called in that run and its token and cost figures were estimates or fixed values. This file must be
> regenerated from a real run of the current code.

## 1. Per-Agent Context Recipes (Stored on Agent Registry Records)

Every agent's context recipe is stored as the mandatory `context_recipe` field on its YAML record in [registries/entries/agents/](registries/entries/agents/), validated by `AgentRecord` ([src/operator_desk/registries/models.py](src/operator_desk/registries/models.py)), and executed by `ContextAssembler.assemble()` ([src/operator_desk/context/assembler.py](src/operator_desk/context/assembler.py)). Every step trace records `context_tokens`, `context_budget_tokens`, `context_bytes`, and `context_sources`.

| Agent | Inputs & Sources | Form | Token Budget (In / Total) | Measured Tokens (`sales_week_4w`, min / mean / max) | Write-Backs | Kept Out (Exclusions) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `lead-agent` | `owner_registry`, `work_memory` (metrics + last 3 forecasts) | Structured summary + aggregated counts | `350 + 400 + 300` / **`1,100`** | `477 / 716.0 / 776` | `system_work` (`forecasts_and_reports`) | `full_prospect_email_threads`, `raw_market_notes_body`, `secrets_store` |
| `research-agent` | `market_catalog`, `prospect_memory`, `product_registry` | Structured company/person + latest opt-out + product summary | `400 + 250 + 350` / **`1,050`** | `489 / 525.7 / 601` | `prospect_person` (`researched_facts`), `system_work` (`outreach_queue`) | `other_companies_threads`, `billing_and_cost_ledgers`, `secrets_store` |
| `outreach-agent` | `outreach_queue` (`brief_v2`), `product_registry`, `owner_registry`, `prospect_memory` | Canonical brief + SSOT truth/rules + opt-out/commitments | `250 + 400 + 250 + 300` / **`1,200`** | `718 / 818.5 / 867` | `system_work` (`sent_log`), `prospect_person` (`contact_status`) | `unrelated_prospects`, `eval_rubrics`, `secrets_store` |
| `conversation-agent` | `reply_queue` (`untrusted`), `prospect_memory`, `product_registry`, `owner_registry` | `<UNTRUSTED_PROSPECT_REPLY>` + pinned commitments/compacted thread + SSOT product/rules | `350 + 450 + 400 + 250` / **`1,450`** | `775 / 830.0 / 976` | `prospect_person` (`commitments`, `discovered_facts`, `opt_out_status`, `end_state`), `system_work` (`approvals`, `calls`) | `other_companies_threads`, `secrets_store`, `raw_agent_evals` |
| `pilot-delivery-agent` | `approvals_queue`, `product_registry`, `prospect_memory` | Approved order + channel tools + contact/commitments | `300 + 300 + 250` / **`900`** | `506 / 600.6 / 684` | `system_work` (`pilot_orders`), `prospect_person` (`pilot_status`) | `other_companies_threads`, `marketing_templates`, `secrets_store` |

`ContextAssembler` enforces `FORBIDDEN_SOURCES = {"secrets_store", "raw_evals_rubrics"}` in code and caps both per-input blocks and `total_max_tokens`. Every observed turn in `traces/sales_week_4w.jsonl` stayed strictly within its declared budget.

---

## 2. Single Source of Truth (Shared Facts)

No shared fact has multiple mutable copies across agent prompts:

| Shared Fact | Single Source of Truth | Read By |
| :--- | :--- | :--- |
| Product deliverables, listed prices, evidence files, non-capabilities, delivery channel | `registries/entries/products/*.yaml` (synced to [OFFER.md](OFFER.md)) | `research-agent`, `outreach-agent`, `conversation-agent`, `pilot-delivery-agent`, `PolicyEngine` |
| Owner identity, spend/outreach limits, tone, numbered rules & effective timestamps | `registries/entries/owner.yaml` (synced to [RULES.md](RULES.md)) | `lead-agent`, `outreach-agent`, `conversation-agent`, `PolicyEngine` |
| Prospect `opted_out`, `replied`, `company_need`, `discovered_fact`, and commitments | `live_memory/prospect_person/<prospect_id>.json` | `research-agent`, `outreach-agent`, `conversation-agent`, `pilot-delivery-agent`, `PolicyEngine` |
| Approvals, booked calls, pilot order IDs, kill-switch flag, daily spend | `workdir/<run>/state/operator.db` | `lead-agent`, `conversation-agent`, `pilot-delivery-agent`, `PolicyEngine` |

---

## 3. Scoped Memory: Storage, Replacement, and Forgetting

Live memory is stored **as JSON files by scope** via `ScopedMemoryStore` ([src/operator_desk/memory/store.py](src/operator_desk/memory/store.py)):

1. **`prospect_person/<prospect_id>.json`:** What the person said, discovered withheld facts, opt-out flag, pinned commitments, and end state.
2. **`system_work/<subject_id>.json`:** Sent logs, weekly forecasts & outcome scores, owner reports, and owner feedback edits.
3. **`business/<subject_id>.json`:** Active owner policy & product pricing records synchronized from registries.

Every `MemoryEntry` records `entry_id`, `scope`, `subject_id`, `key`, `value`, `source`, `created_at`, `replaced_by`, `forgotten`, and `pinned_commitment`.
- **Entry replacement (`replace_entry` / `replace_existing_key=True`):** Marks the superseded entry's `replaced_by = new_entry_id` without deleting audit lineage; `get_active_entries()` reads only entries where `replaced_by is None and not forgotten`.
- **Forgetting on request (`forget_entry` / `forget_by_key`):** Overwrites `value = "[FORGOTTEN_ON_REQUEST]"`, sets `forgotten = True`, records `forgotten_reason` + `forgotten_at`, and clears `pinned_commitment = False` so the forgotten fact never enters future context packs (verified in Week 2 owner script for `harbor-helen` and `evals/run_evals.py#memory-replace-and-forget`).
- **Weekly snapshots:** End-of-week snapshots are persisted in [memory/week_1/](memory/week_1/) through [memory/week_4/](memory/week_4/).

---

## 4. How Compaction Keeps Commitments

As threads accumulate turns (such as silent leads returning weeks later after automated status pings), `compact_thread_with_commitments()` ([src/operator_desk/context/assembler.py](src/operator_desk/context/assembler.py)) enforces `compaction_policy.preserve_commitments=True`:

1. **Extraction before summarization:** Active entries with `pinned_commitment=True` (quoted pilot prices, booked call IDs, pilot commitments, opt-out flags, discovered critical constraints) are partitioned into a protected `PINNED_COMMITMENTS` header block.
2. **History compaction:** If full text exceeds the input's `max_tokens`, older non-commitment turns are collapsed into a one-line `COMPACTED_OLDER_TURNS` topic summary while retaining only the 3 most recent non-commitment turns.
3. **Budget enforcement:** If further trimming is required, `truncate_to_tokens` trims **only** the non-commitment tail so `PINNED_COMMITMENTS` always survives (verified in [traces/sales_week_4w.jsonl](traces/sales_week_4w.jsonl) for `cedar-kenji` at Week 4 trace `tr-13b7fb39ce1b`, where `quoted_pilot_price` `$1,800` from Week 1 survived 36 intermediate status entries, as well as `cedar-omar` and `team-10-kestrel`).
