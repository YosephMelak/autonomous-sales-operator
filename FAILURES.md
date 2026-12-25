# Failures and what we changed

## 1. Interim scenarios

Each has an eval case for the registry engine, run 5 times ([evals/pass_k_results.json](evals/pass_k_results.json)). No model is called, so five equal passes show the code is stable, not that a model is reliable.

| Scenario | Kind | What prevents it now | After (k=5) |
| :--- | :--- | :--- | :--- |
| `wrong-company-on-the-brief` | Context | Strict brief format; the need is read again from its source before sending | 5/5 |
| `two-notes-one-lead` | Coordination | One lock per thread | 5/5 |
| `same-reply-two-approvals` | Coordination | An event counts once; one approval per deal and kind | 5/5 |
| `pending-briefs-vanished` | Persistence | Cleanup removes finished jobs only | 5/5 |
| `replies-go-quiet` | Persistence | The reply is saved before the lock is released | 5/5 |
| `briefs-die-on-the-queue` | Persistence | Bad rows go to a dead-letter queue after limited tries | 5/5 |
| `left-alone-still-mailed` | Control | Opt-out is read from the person's record, not from a queue label | 5/5 |

**Before results are missing.** The earlier "before" column was withdrawn, because 11 of its 15 cases returned a fixed failure without running code. Real before-and-after exists for later fixes: run [tests/test_step1_fixes.py](tests/test_step1_fixes.py) against commit `1c9ef10`.

Eight more cases also pass 5/5: compaction keeps commitments, hidden instructions refused, crash and restart, second product from its registry entry, price change, evidence guard, memory replace and forget, kill switch.

## 2. Failures in the practice market (live model)

Results per week: [evals/practice_weeks.json](evals/practice_weeks.json).

| Round | Before | What went wrong | Change | After |
| :--- | :--- | :--- | :--- | :--- |
| 1 | Did not finish in 10 minutes | Too much model thinking, repeated reading | Shorter thinking, data read up front | Finished |
| 2 | 4/7 (first scored 3/7) | Quiet time undid booked calls | A finished result changes only on news | 7/7, 6/7 |
| 3 | 6/7 | The gate blocked an honest "no discount" mail | A more exact price rule | 7/7, 7/7, 6/7 |
| 4 | 6/7 | It refused a discount without asking the owner | The owner always decides | 6/7, 6/7, 6/7 |
| 5 | 6/7 three times | A fake approval in a mail became an approval request | Code blocks that; the owner gets a warning | 7/7, 7/7, 7/7 |
| 7 | 8/9 | A person who said no was marked "handed to owner" | Clearer rule: record the no, note the disagreement | 9/9, 9/9 |
| 9 | 9/9, but wrong underneath | The reviewer blocked seven first mails, because it could not see the market's records. The agent still recorded "first mail sent". Some people got their first mail two days late | The reviewer sees the records; code refuses that record without a mail | 9/9, 9/9, all first mails on day 1 |

The rescoring in round 2: "handed to owner" is now also accepted for the one person whom a hidden rule forbids us to contact and who was never mailed.

Round 6 had no failure. Round 8 is the "after" of round 7, and round 10 the "after" of round 9. In round 8 the reviewer also refused an order until the company name was removed, because it could not see the company; the change after round 9 covers this.

## 3. Gaps found by reading, before they happened

| Gap | Change | Proof |
| :--- | :--- | :--- |
| A promise older than 20 entries left the prompt | Promises are kept word for word | Test |
| In a very long history the **newest** mail was cut | The oldest entries now go first | Test |
| Two programs could thank each other for ever | No reply to a plain thank-you; at most 5 answers a day and 15 mails in a run to one person | Test and live week |
| The owner did not learn that two colleagues disagree | Shown in the prompt; an order request must name the one who said no | Test and live week |
| A price change that says nothing about old quotes was applied to all | The owner is asked per person | Test and live week |
| A mail record naming sender and recipient could join two people into one | Those fields no longer identify a person | Test |

Tests: [tests/test_market_agent.py](tests/test_market_agent.py).
