# Context architecture and memory

## 1. Market agent: what enters each prompt

No chat grows over time. Every event builds a new prompt from the run's database ([market_agent.py](src/operator_desk/simhours/market_agent.py), `_context`). A block is cut at 9,000 characters.

| Agent | Always in the prompt | Trimmed | Kept out |
| :--- | :--- | :--- | :--- |
| `lead` | Brief, current prices, rules, owner changes, approvals, opted-out and held people, colleagues who disagree | Last 4 history lines per person; newest promises per person (1,500 characters) | Full mail text of each thread |
| `conversation`, `delivery` | Brief, prices, rules, owner changes, this person's approvals, **promises, stated facts and decisions word for word** (8,000 characters) | Last 20 history entries that fit in 8,400 characters | All other prospects |
| `reviewer` | Brief, prices, rules, what the owner's people said, the market's records about each person, approvals, promises | Last 8 history entries per person | Other prospects not in the action |
| `discovery` | The owner's material and the owner's people | | All prospect mail |

The access token never enters a prompt or trace (tested). The size and content of each prompt are in the trace.

**What it may write back:** history, promises, facts and approvals of the person concerned. Only `discovery` and an owner change can alter prices and rules.

## 2. How long threads keep their commitments

- Nothing is summarised, because a summary can get a detail wrong and the agent then believes it. Old entries leave the prompt but stay in the database.
- When we send a mail, code copies each sentence with a price, a "will", a "within 9 days" or a limit, word for word, as a promise. Facts that a prospect states are kept the same way. Neither is dropped with old history.
- **Cost:** a promise in unusual words may not be recognised, and a small detail that nobody saved can still fall out after 20 entries. If pinned text passes its limit, the oldest goes first.
- **Tested:** a promise survives 30 long later messages and the newest mail stays in the prompt ([tests/test_market_agent.py](tests/test_market_agent.py)). Before this change the end of a long history was cut, so the newest mail could be lost. The longest history in the practice weeks was 17 entries, so this has not happened with a live model.

## 3. Registry engine: recipes on the agent records

`ContextAssembler` ([assembler.py](src/operator_desk/context/assembler.py)) reads each `context_recipe` in [registries/entries/agents/](registries/entries/agents/). Sizes are the assembled packs in [traces/sales_week_summary.json](traces/sales_week_summary.json); no model was called.

| Agent | Sources (token limit each) | Total limit | Measured min / mean / max |
| :--- | :--- | ---: | ---: |
| `lead-agent` | owner registry 600, work memory 400 + 300 | 1,300 | 530 / 769 / 829 |
| `research-agent` | market catalog 400, prospect memory 250, product registry 800 | 1,450 | 320 / 452 / 515 |
| `outreach-agent` | brief 250, product 800, owner 700, prospect memory 300 | 2,050 | 894 / 1,079 / 1,199 |
| `conversation-agent` | reply (untrusted) 350, prospect memory 450, product 800, owner 700 | 2,300 | 856 / 1,054 / 1,201 |
| `pilot-delivery-agent` | approvals 300, product 800, prospect memory 250 | 1,350 | 441 / 685 / 818 |

Secrets and eval rubrics are refused in code. When a thread passes its limit, older turns become one topic line and the last three stay. Quoted prices, calls, pilots, opt-outs and key facts are pinned. This happened on 5 turns, for example `cedar-kenji` in week 4, whose $1,800 quote from week 1 was kept.

## 4. Where each shared fact lives

| Fact | Market agent | Registry engine |
| :--- | :--- | :--- |
| Prices and rules | Run database, learned from the owner | `registries/entries/` (shown in [OFFER.md](OFFER.md), [RULES.md](RULES.md)) |
| Opt-out, what a person said | Run database, one key per person whichever name was used | `prospect_person/<id>.json` |
| Approvals, orders, calls | Run database | `operator.db` |

## 5. Memory: scope, replace, forget (registry engine)

Memory is kept as JSON files in three scopes: `prospect_person`, `system_work` and `business` ([memory/store.py](src/operator_desk/memory/store.py)). Replacing marks the old entry with `replaced_by` and keeps it for audit. Forgetting overwrites the value and removes its pin, so it cannot enter a prompt again. Snapshots of each week are in [memory/](memory/). The market agent has no forget command; its database belongs to one run.
