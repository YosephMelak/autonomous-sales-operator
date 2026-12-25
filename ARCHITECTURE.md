# Operator Desk: architecture

Designed from [interim/world.yaml](interim/world.yaml) and the seven failure scenarios in [interim/scenarios/](interim/scenarios/). The repository holds **two runners** built on the same ideas and sharing the same guards ([policy/guards.py](src/operator_desk/policy/guards.py)):

| | Market agent | Registry engine |
| :--- | :--- | :--- |
| Used for | The Sim Hours market (Operator contract v1) | The compressed 4-week sales week in this repository |
| Code | [src/operator_desk/simhours/](src/operator_desk/simhours/) | [src/operator_desk/runtime/engine.py](src/operator_desk/runtime/engine.py) |
| Facts come from | The run's brief, the world's tools and the owner's people | [registries/entries/](registries/entries/) |
| Decides with | A live model, then a reviewer, then code | Fixed logic by default; a model is optional |

They are separate because the market's tools and rules are only known once a run starts, while the engine's are declared in advance. The cost is two code paths to keep in step.

## 1. Agents, roles and tools

**Market agent** ([market_agent.py](src/operator_desk/simhours/market_agent.py)). Tools are found at run time and sorted by kind; [gate.py](src/operator_desk/simhours/gate.py) treats an unknown tool as one that contacts a person.

| Agent | Role | Sees |
| :--- | :--- | :--- |
| `lead` | Plans, first mails, follow-ups, owner changes | Every prospect in short form |
| `discovery` | Learns prices, rules, limits; asks the owner's people, and in quiet moments each prospect, a fixed question | Owner material only |
| `conversation` | Answers one person, books calls, accepts a no | That person, and what colleagues at the same company told us |
| `delivery` | Carries out owner decisions; code places an approved order when product, price and week are clear | That person and the approval |
| `reviewer` | Checks mails, calls and orders before the code gate | The action, rules, recent history, promises |

**Registry engine.** Each agent is a YAML record in [registries/entries/agents/](registries/entries/agents/): `lead-agent` (plan, forecast, goal alerts), `research-agent` (matches a product, writes a brief), `outreach-agent` (checks and sends), `conversation-agent` (replies, opt-outs, calls, approvals) and `pilot-delivery-agent` (submits approved pilots, reports when live).

## 2. How work moves

```text
Market agent:  event -> saved to disk -> one worker, in order -> specialist proposes -> reviewer -> code gate -> world tool (with a key)
Registry engine: lead -> pipeline queue -> research -> outreach queue -> outreach (policy) -> mail sandbox
                 reply -> conversation (lock per thread) -> approvals queue -> owner -> pilot delivery -> delivery channel
```

An opt-out and an owner change take effect in code the moment the event arrives, before the queue. While an owner change is unread, no price can be sent. Heartbeats go behind customers and decisions. When no event waits, the agent repeats writes that met an outage and keeps open promises to come back to someone.

## 3. One agent or several

| Choice | Reason | Cost | Measured effect |
| :--- | :--- | :--- | :--- |
| Separate `conversation` agent | It reads text from strangers. It sees one person, so it cannot leak another's details | More model calls | Not measured against one agent |
| Separate `reviewer` | Rules in plain words need judgement, and the writer should not mark its own work | One more call per batch | Not measured with and without |
| One `outreach-agent` drafts **and** sends (the interim world had two) | No queue between them where a price or company can go stale | A larger agent | Not measured; an earlier figure was withdrawn because the two-agent version was never run |
| Price, opt-out and approval in code, not in an agent | A model can be talked round | Sometimes too strict | Practice rounds before and after: [FAILURES.md](FAILURES.md) |

## 4. Persistence and recovery

- **Market agent:** events, history, approvals and a ledger of every write are in SQLite ([agent_state.py](src/operator_desk/simhours/agent_state.py)). Events are stored before work starts and duplicates are ignored. Each write gets a fixed key. If a tool accepts a key, a retry reuses it; if not and the answer was lost, it is not sent again. A cut-off or incomplete model answer counts as a failure: asked again, then the backup model, then parked and reopened.
- **Registry engine:** checkpoints, idempotency records, locks, queues and the kill switch are in SQLite ([checkpoints.py](src/operator_desk/persistence/checkpoints.py)). One job is claimed at a time, so a crash strands nothing.

## 5. Policy tiers

`act`, `act_and_tell_owner`, `wait_for_owner_approval` and `never`, set in [policy/engine.py](src/operator_desk/policy/engine.py) and listed in [AUTONOMY.md](AUTONOMY.md). The market agent does not use the tier names; its gate enforces the same lines.

## 6. New product, rule or agent

- **Product (registry engine):** add a YAML file in `registries/entries/products/`. `schema-audit-pack` went from first mail to a live pilot this way, through the same agents ([traces/sales_week_summary.json](traces/sales_week_summary.json)).
- **Owner rule or price:** edit the YAML and reload; the next policy check uses it. In the market, an `owner.changed` event updates the stored prices and rules.
- **Agent (registry engine):** add a YAML record with its `context_recipe`. New behaviour still needs code.
- **Market agent:** products and rules come from the run itself, not from these registries.
