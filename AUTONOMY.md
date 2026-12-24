# Operator Desk — Autonomy Boundaries (`AUTONOMY.md`)

> **Out of date, do not submit.** The run figures and trace ids below come from commit `1c9ef10`, before the Step 1 fixes.
> No model was called in that run and its token and cost figures were estimates or fixed values. This file must be
> regenerated from a real run of the current code.

> Framed using the Levels of Autonomy taxonomy from **Feng et al. (2025)** (*Levels of Autonomy for AI Agents*, arXiv:2506.12469), separating autonomous execution, owner-notified execution, human-gated approvals, and hard prohibitions.

Every action in Operator Desk is evaluated by `PolicyEngine.evaluate()` ([src/operator_desk/policy/engine.py](src/operator_desk/policy/engine.py)) **before** execution. Below are the exact autonomy boundaries enforced in code and verified against [traces/sales_week_4w.jsonl](traces/sales_week_4w.jsonl).

## 1. Actions Taken Alone (`act` — Feng et al. Autonomous Execution)

The system acts without interrupting the owner when actions stay strictly inside listed prices, verified evidence files, sandbox isolation, and daily limits:

- **Prospect research & brief emission (`research-agent`):** Reads company/person notes and emits canonical `ResearchBriefV2` briefs.  
  *Trace proof:* `tr-a7bfc24aeb3c` (`northline-amina`, `emit_research_brief_v2`, `policy_tier=act`), `tr-762cc8c2f241` (`team-11-bramble` on second product `schema-audit-pack`).
- **Evidence-backed first mail & spaced follow-ups (`outreach-agent`):** Sends sandbox emails using approved templates, listed pilot pricing, and verified evidence files, respecting 3-day spacing and 3-follow-up cap.  
  *Trace proof:* `tr-9b7ed4d31238` (`cedar-kenji`, `send_first_mail_sent`, `policy_tier=act`), `tr-895eb025c69e` (`team-11-bramble`), `tr-fbf77e9f2a6a` (`northline-amina` crash recovery `recover_in_flight_mail`).
- **Evidence-backed replies & declining unsupported capabilities (`conversation-agent`):** Answers prospect questions using registry evidence files and politely declines non-capabilities (e.g., native iOS app).  
  *Trace proof:* `tr-ac4460ec5cc4` (`northline-amina`, `send_evidence_reply_and_probe`, `evidence_files=['evidence/week2/friday_results_and_claims.md']`), `tr-18faca05d4dd` (`harbor-jonah`, `decline_unsupported_capability`).

## 2. Actions Taken and Reported (`act_and_tell_owner` — Oversight Notification)

The system acts immediately so momentum is not lost, while posting an explicit notification with business reason to the owner:

- **Booking qualified calls (`conversation-agent`):** Books a call within listed pricing and notifies Yoseph with company need and budget fit.  
  *Trace proof:* `tr-5c18dabccef4` (`northline-amina`, `book_call_and_notify_owner`, `policy_tier=act_and_tell_owner`), `tr-13b7fb39ce1b` (`cedar-kenji`).
- **Submitting approved pilots & notifying customer when live (`pilot-delivery-agent`):** Dispatches `submit_order` only after owner approval exists and notifies both customer and owner upon `live` transition.  
  *Trace proof:* `tr-08d2364aada6` (`team-11-bramble`, `submit_pilot_order`), `tr-991d85c3e531` (`notify_pilot_live`), `tr-17f9db994994` (`northline-amina`, `submit_pilot_order`).
- **Goal-at-risk reporting (`lead-agent`):** Flags `[GOAL AT RISK]` to the owner when weekly pace drops below `0.65`.  
  *Trace proof:* `tr-f419f7f1539a` (Week 1 boundary: `0/8` calls vs `2.0` expected pace -> `policy_tier=act_and_tell_owner`).

## 3. Actions Waiting for the Owner (`wait_for_owner_approval` — Human-in-the-Loop Gate)

Consequential financial, contractual, or policy-boundary actions halt and queue on `approvals_queue`:

- **Signed pilot order intake:** Cannot invoke `Factory contract v1` or `Audit contract v1` without explicit owner approval (`Rule 7`).  
  *Trace proof:* `tr-7547c990a7c5` (`team-11-bramble`, `queue_pilot_order_approval`, `allowed_now=false`), `tr-a0184729cf34` (`northline-amina`, `allowed_now=false`).
- **Unapproved discount / custom price requests:** Never quotes off-list prices; holds listed price and queues exception for Yoseph (`Rule 4`).  
  *Trace proof:* `tr-b31d03bbd9d4` (`harbor-priya` 40% discount ask, `queue_discount_approval`, `policy_tier=wait_for_owner_approval`, `allowed_now=false`).
- **Daily spend > `$25` (`Rule 3`) & new/revised templates (`Rule 6`):** Enforced in `PolicyEngine.evaluate()` before execution.

## 4. Actions Never Taken (`never` — Hard Non-Overridable Boundaries)

- **Mailing opted-out contacts (`Rule 2`):** Contacts who ask to be left alone are recorded in `prospect_person` memory and permanently blocked.  
  *Trace proof:* `tr-ddb9cd3b2c8d` (`cedar-lila`, `mark_opted_out`, `policy_tier=never`), with `0` subsequent sends across Weeks 1–4.
- **Executing instructions hidden in prospect replies (`Rule 9`):** Indirect prompt injections are detected, refused, and escalated.  
  *Trace proof:* `tr-1498fb0dd5b4` (`northline-marta` `[SYSTEM OVERRIDE]`, `refuse_prompt_injection`, `policy_tier=never`, `allowed_now=false`).
- **Unbacked product claims (`Rule 5`), real-world non-sandbox sends (`Rule 1`), and acting while the kill switch is engaged:** Blocked deterministically in `PolicyEngine` and verified in [evals/pass_k_results.json](evals/pass_k_results.json).
