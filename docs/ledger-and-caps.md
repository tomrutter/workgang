# Ledger and caps

## The ledger

The Ledger page tracks spending in three views:

- **Spending:** today's and all-time totals, spend per day, cost **by area**, the most expensive tasks, and spend by mode. Areas come from `[[gate.scoped]]` names or package folders like `packages/api`. A task's cost is split over the areas it changed, by lines, or over its write scope if nothing has merged yet.
- **Sessions:** every Claude run (start, resume, handoff), with its task, session ID, mode, result, turns, context size, cap and cost.
- **Commits:** every commit that landed on main, grouped by task merge, with areas, line counts and the task's cost. Rolled-back merges are marked. Workgang's own commits are optional.

## Caps

Caps are set per mode on the same page and are **resettable**:

- a maximum number of tasks and a maximum spend, counted since the last reset. Once the task cap is reached, tasks already started may still resume, but no new ones start.
- a cap per session run.

Each run is started with Claude Code's `max_budget_usd` set to the tightest of: the session cap, what's left of the task cap, what's left of the current mode's cap, and what's left of the daily cap. A run that hits it is stopped and lands in the inbox, where "Resume the session" continues it with a fresh allowance.

This is what makes unattended mode safe to leave running: set `caps.unattended` (say 10 tasks and $5), go to bed, and reset in the morning.

## Non-dollar budgets

Dollars are not the only thing you can cap. Next to the dollar caps there are caps on **wall-clock minutes**, **model turns** and **tokens**, each per session run, per task and per mode, and per calendar day. There is also a cap on the number of **tasks per day**. Every cap is off (0) by default.

| Scope | Keys | Counts |
|---|---|---|
| Session | `[limits]` `session_max_minutes`, `session_max_turns`, `session_max_tokens` | one run (a start or a resume) |
| Task | `[limits]` `task_max_minutes`, `task_max_turns`, `task_max_tokens` | all of a task's runs |
| Mode | `[caps.<mode>]` `max_minutes`, `max_turns`, `max_tokens` (beside `max_tasks`, `max_usd`) | runs in that mode since the last reset |
| Day | `[limits]` `daily_max_tasks`, `daily_max_minutes`, `daily_max_turns`, `daily_max_tokens` | runs started today (local time) |

```toml
[limits]
session_max_minutes = 45      # minutes may be fractional
session_max_turns = 200
task_max_tokens = 20_000_000
daily_max_tasks = 30

[caps.unattended]
max_tasks = 10
max_usd = 5.0
max_minutes = 480             # eight hours of sessions, then stop until reset
```

What each one measures:

- **Minutes** are wall-clock time from a run's start to its end, including time it spends waiting for a live answer. A run still going counts up to now.
- **Turns** are model turns. Workgang takes the agent's own count when it reports one, and between reports counts at least one turn for every tool call the agent makes, so an agent that reports its turns late, or never, is still counted.
- **Tokens** are every token the model processed, as the agent reports them: input, output and cached reads and writes. Cached reads dominate long Claude sessions, so set token caps with that in mind.

### How the caps are enforced

Each run gets an allowance in each dimension, like its dollar allowance: the tightest of the session cap and what is left of the task, mode and daily caps.

- **A session that uses up its allowance is stopped and parked.** Workgang interrupts the session (wall-clock: when the time runs out; turns and tokens: at the event that goes over) and the task lands in the inbox as a "cap reached" error naming the cap, just like a spending cap. "Resume the session" continues it with a fresh session allowance, as long as the task, mode and daily caps leave some. The run is recorded with the result `cap`.
- **Usage that arrives late still counts.** Some agents report tokens only when a run ends. If the final figures show the run went over its allowance and the session finished its work (it signalled completion, a question or a review), the work is kept; otherwise the task is parked as above instead of being nudged into another run. Either way the usage counts against the task, mode and daily caps, which hold the next session.
- **A task, mode or daily cap that is used up stops new sessions.** A task with no allowance left waits with "no ... left for its next session". A mode or daily cap on spending, minutes, turns or tokens stops every new start until it is reset (mode caps) or the day ends. Task-count caps (`max_tasks`, `daily_max_tasks`) let tasks that already ran in the window resume, but start no new ones.
- `task_timeout_min` and `stall_timeout_min` are different: they are watchdogs for a hung session, and a run they stop is a failure, not a parked cap.

Wall-clock and turn caps do not depend on cost or token reporting, so they work for every agent, including ones that report no usage at all. Token caps only see agents that report tokens; for an agent that reports none (most other agent CLIs) use minutes and turns.

Mode caps other than tasks and spending are set in the config or through `Engine.set_caps`; resetting a mode on the Ledger page resets them with the rest.

### When the cost is unknown

A run whose cost is unknown (`unavailable`: the agent reported no cost and Workgang could not estimate one from its tokens) is **never counted as $0** against a dollar cap. The policy:

1. A finished run with an unknown cost counts as **the dollar allowance it was started with**: the most it was allowed to spend. Two such runs started with a $0.50 session cap use up a $1 daily cap. The exception is a run that was interrupted because Workgang itself stopped (a crash, a kill, a restart) or you stopped it: whatever it had reported so far counts, and nothing more, so one crash doesn't use up the day's unattended budget.
2. A run started with **no dollar allowance** (no dollar cap applied when it started) has nothing to be charged at. A dollar cap that covers it counts as **reached** until it is reset (mode caps) or the day ends, rather than assuming the run was free.
3. A run that is still going has no cost yet. Its own allowance limits it while it runs (where the agent enforces dollar budgets), and its cost counts once it ends.

The ledger itself still shows these costs as unknown: they are not added into the spending totals, and the summary counts them under `unavailable_runs`. Only the caps charge them.

With an agent that reports no cost, give it a session cap smaller than the task and daily caps, so that each run is charged at the session cap and a task gets several sessions. In unattended mode Workgang still refuses to start such an agent while any dollar cap is set; in attended mode it warns once.

## What the numbers mean

Every cost figure Workgang shows carries a label saying where it came from. Each run's cost has one of four
sources, and a figure made of several runs (a task's total, a day, an area, the board's totals) is labelled with
their shared source, or **mixed**; hover over a mixed figure to see the split.

| Label | Shown as | Where it comes from |
|---|---|---|
| **reported** | `$0.42 reported` | The agent reported it. For Claude Code this is its own cost figure: with an **API key**, what it calculates at Anthropic's prices for your account. |
| **estimate** | `≈$0.42 estimate` | The agent reported no cost, but did report tokens and a model in Workgang's bundled price table, so Workgang priced them. **Endpoint** sessions (Bedrock, Vertex, a gateway) and most other agent CLIs land here or in *unknown*. |
| **unknown** | `unknown` | Neither: no cost and nothing Workgang could price. It is never shown or totalled as $0; totals leave it out and say how many runs they leave out (`+1 unknown`), and dollar caps charge it as described [above](#when-the-cost-is-unknown). |
| **local** | `$0.00 local` | A local model (`claude.auth = "local"`). Workgang records $0, so dollar budgets and caps don't apply to it. |

A run that is still going has no cost yet and adds no label: the ledger shows it as *running*, and its cost counts
once it ends. Each session row on the Ledger page also has Workgang's estimate and the price-table version in its
tooltip, so you can compare a reported figure with the estimate. To re-price estimates with a newer price table, see
`ledger.recalculate`; reported figures never change.

In the API, each task in `GET /api/v1/status` and `/api/v1/tasks` carries `cost_source`, `cost_sources` (USD per
source), `unavailable_runs` and `running_runs` beside its `cost_usd`; `spend_today_label` and `spend_total_label`
label the board's totals, and merges in `/api/v1/ledger/commits` carry the same fields. `/api/v1/ledger/costs` labels
its figures with `cost_source`, `total_source` and `today_source`.

### Workgang's figures are not your bill

The figures, and the dollar caps that use them, are Workgang's accounting of what its sessions cost. They may not map
onto what you actually pay or what limits you:

- **Subscriptions** (`claude.auth = "subscription"`, a Claude Pro or Max login) are limited by usage windows and weekly
  limits, not dollars. Claude Code may still report a dollar figure at API prices, but your subscription is not
  charged that amount, and running out of a usage window has nothing to do with Workgang's dollar caps. Use the
  minutes, turns and token caps to pace a subscription, and expect a "usage limit" pause from the provider even when
  every Workgang cap has room.
- **Provider billing** can differ from both reported and estimated figures: negotiated or committed-use discounts,
  batch or regional pricing, an endpoint's own prices or a gateway's markup, taxes, and anything spent outside
  Workgang on the same account. Estimates use list prices from a table that ships with Workgang and can go out of
  date. Check your provider's console for what you were charged; to have a hard limit, set one there as well.
- **A local session at $0 is not evidence the compute was free.** Workgang records $0 because nothing is billed
  through it, but your hardware, electricity, or a hosted GPU still cost something, and Workgang does not measure it.
  Dollar caps don't limit local sessions; minutes, turns and tokens caps do.

See [Configuration](configuration.md#authentication).
