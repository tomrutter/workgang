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

## What the numbers mean

- **API key** sessions record Claude Code's reported cost.
- **Endpoint** sessions record Claude Code's estimate at Anthropic's list prices, which may not be what your endpoint charges.
- **Local** sessions record $0, so dollar budgets and caps don't apply to them.

See [Configuration](configuration.md#authentication).
