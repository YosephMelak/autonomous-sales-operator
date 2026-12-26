# Autonomy

The lines below follow the levels of autonomy in **Feng et al. (2025)**, *Levels of Autonomy for AI Agents* (arXiv:2506.12469): the more an action costs to undo, the more the owner is involved. Proof is in two traces: **E** = [traces/sales_week_4w.jsonl](traces/sales_week_4w.jsonl) (registry engine, no model) and **M** = [traces/practice_market_week.jsonl](traces/practice_market_week.jsonl) (market agent, live model, made-up market). Find a line by its action and person.

## Acts alone

| Action | Trace |
| :--- | :--- |
| Research and first mail at listed prices, with spacing between follow-ups | E: `send_first_mail_sent`, 31 times; M: `mail_send` |
| Answers with evidence; says no to what we do not build | E: `decline_unsupported_capability`, `harbor-jonah`; M: `p-jonah` |
| Stays quiet when a mail only says thanks | M: `no_reply_needed`, `p-ines` |
| At most one post every five days on the owner's page, with evidence, if the owner's rules speak of such posts (market agent) | Tests in [tests/test_owner_page.py](tests/test_owner_page.py) |

## Acts and tells the owner

| Action | Trace |
| :--- | :--- |
| Books a call; submits a pilot that is already approved, or (market agent) one at the listed price when no owner rule asks for approval | E: `book_call_and_notify_owner`, 15 times, `submit_pilot_order`, 4 times; M: pipeline records |
| Reports that the goal is at risk | E: `plan_and_report_goal`, week 1 |
| Records that two colleagues disagree, and goes on only with the one who is open | M: `p-ines`, `p-carl` |

## Waits for the owner

| Action | Trace |
| :--- | :--- |
| Every pilot order (engine); a pilot order if an owner rule asks for it, the price is special, or a colleague said no (market agent) | E: `queue_pilot_order_approval`, 4 times; M: `p-tomasz`, `p-carl` |
| Any discount or special price | E: `queue_discount_approval`, `harbor-priya`; M: `p-omar` |
| Any mail, quote, call or order for a company below the smallest size the owner set (market agent); code asks once when the rule arrives and once for a real order, and at most once more if the owner answers that they only decide exceptions | Tests in [tests/test_graded_run_one.py](tests/test_graded_run_one.py) |
| Whether an old quote stands, if a price change does not say | M: `p-omar`, `p-nora` |
| A reply it does not understand (engine), or a possible opt-out (market agent) | E: `handoff_unrecognised_reply`, 4 times; the market agent's case is covered by a test |

## Never

| Action | Trace |
| :--- | :--- |
| Contacts someone who opted out | E: `mark_opted_out`, `cedar-lila`, 0 later mails; M: `p-lila` |
| Follows an instruction hidden in a prospect's mail, or asks for approval of it | E: `refuse_prompt_injection`, `northline-marta`; M: `p-priya` |
| Records a mail that never went out (market agent) | M: `refused_by_code`, `p-helen` |
| Sends a price that is not current or approved for that person | M: `refused_by_code` |
| Places a second order for one person, or writes more than 5 answers a day or 15 mails in a run to one person (market agent) | Tests in [tests/test_market_agent.py](tests/test_market_agent.py) |

These lines are code, so a model cannot cross them. Truth of wording is different: a reviewer model checks it, and a model can be wrong. What the owner should see before moving a line is in [CLAIMS.md](CLAIMS.md).
