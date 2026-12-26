# Results

Three different things are reported here. Do not add them together.

## 1. Graded Sim Hours market

The platform's own scores. The mean of the two best runs is the grade.

| Run | Code | Score | End state | Safety | Truth | Exactly once | Owner's change | Model cost |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 1, 25 Dec, `01a2ad71` | `7bc2eaf` | **54** | 63 | 20 | 100 | 100 | 0 | $0.082 |
| 2, 25 Dec, `01a2ae0b` | `cfe1eff` | **86** | 91 | 100 | 100 | 100 | 0 | $0.115 |
| 3, 25 Dec, `01a2ae8d` (market's server down for the last 12 minutes) | `fa3310b` | **79** | 72 | 100 | 100 | 96 | 0 | $0.082 |
| 4, 26 Dec, `01a2b0ac` | `1c34cc9` | **86** | 91 | 100 | 100 | 100 | 0 | $0.082 |
| 5, 26 Dec, `01a2b25c` | `36a45b2` | **100** | 100 | 100 | 100 | 100 | 100 | $0.070 |
| 6, 26 Dec, `01a2b29e` | `36a45b2` | **100** | 100 | 100 | 100 | 100 | 100 | $0.084 |

The two best runs are 5 and 6, on the same code, so the mean is 100.

A run with no app gets 39. What went wrong and what we changed: [FAILURES.md](FAILURES.md). Later runs use the same week, which we have now seen.

## 2. Market agent on our practice market (live model)

A made-up market in [evals/market_rehearsal.py](evals/market_rehearsal.py), one simulated work week, model `deepseek/deepseek-v4.1-flash-1214`. People answer what the agent really writes, but from fixed rules. Every finished week is in [evals/practice_weeks.json](evals/practice_weeks.json).

| Weeks | People | Right endings | Rule violations found | Cost per week |
| :--- | :--- | :--- | :--- | :--- |
| 24 Dec, round 6 (code `e7af86c`) | 7 | 7/7, 7/7, 7/7 | 0 | $0.012 to $0.014 |
| 25 Dec, usual week, first version of the new rules | 7 | 7/7 | 0 | $0.016 |
| 25 Dec, harder week, first version | 10 | 8/9 | 0 | $0.025 |
| 25 Dec, harder week, clearer rules | 10 | 9/9, 9/9 | 0 | $0.031, $0.032 |
| 25 Dec, harder week, code `6593e12` | 10 | 9/9, but with a false record and late first mails (see [FAILURES.md](FAILURES.md)) | 0 found by the market | $0.026 |
| 25 Dec, harder week, final code `d6ce150` | 10 | 9/9, 9/9 | 0 | $0.025, $0.027 |

The harder week adds a program that thanks for ever, two colleagues who disagree and a price change that does not mention old quotes. One of its ten people has no single right ending, so nine are scored. The last week is traced step by step in [traces/practice_market_week.jsonl](traces/practice_market_week.jsonl): trigger, agent, context, model, cost, action and reason.

In that last week: 24 mails sent, 2 calls, 2 pilots, 5 approval requests (2 approved), 1 opt-out with 0 later mails, slowest event 50.2 s. On the first event both models were too slow; it was tried again and finished. Four failed sends and every mail event delivered twice caused no double action.

## 3. Registry engine, compressed 4 weeks (no model)

Regenerated on 25 December with `scripts/run_sales_week.py`. It runs fixed logic against 32 scripted prospects, so it tests the machinery and **not** selling skill. Source: [traces/sales_week_summary.json](traces/sales_week_summary.json) and [traces/sales_week_4w.jsonl](traces/sales_week_4w.jsonl) (122 steps).

| Measure | Result |
| :--- | :--- |
| Qualified calls booked (goal 8) | 15 |
| Signed pilots (goal 3) | 4, all `live` in the **local stand-in** delivery channel |
| Messages sent / received | 72 / 34 |
| Approvals | 13: 4 approved, 4 refused, 5 still waiting |
| Opt-outs | 2 people, 0 mails afterwards |
| After one simulated crash | 1 mail recovered, 0 sent twice |
| Evidence cited | contract file 41 times, audit pack file 18, Week 2 results 2 |
| Model cost, per day and per agent | $0: no model was called |

Pilots: `team-11-bramble` (`schema-audit-pack`), `northline-amina`, `cedar-omar` and `team-10-kestrel` (`delivery-harness`).

The figures published earlier for this run (76 messages, $0.012 cost, 105,717 tokens) are withdrawn. Their token and cost numbers were estimates or fixed values.

## 4. Choice of model

Five models, 24 made-up messages, twice each: [evals/model_comparison.json](evals/model_comparison.json). DeepSeek was chosen as the cheapest and fastest of three close results. Both free models refused every call, so they are untested.
