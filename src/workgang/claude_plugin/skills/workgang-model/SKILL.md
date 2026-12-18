---
name: workgang-model
description: Workgang's data model - goals, plans and tasks, task kinds and statuses, the legal status transitions, the dependency graph, write scopes, the inbox, notes, the decision log, the ledger and caps, and where each lives under .workgang/. Use when reading or reasoning about a repository managed by Workgang (it has a .workgang/ folder), or before planning or driving work in one.
---

# Workgang's data model

Workgang runs Claude Code sessions in parallel, one git worktree per task, over a graph of tasks.
This skill explains what that graph is made of and where every piece is stored. To change anything,
use the `workgang-orchestrate` and `workgang-plan` skills: Workgang owns the state, and you go
through its CLI or HTTP API rather than editing it.

## Goals, plans and tasks

- A **goal** (`G1`, `G2`, ...) is what the user wants.
- A **plan** (`P1`, ...) belongs to one goal and is one way of getting there. It has a priority and an
  optional default write scope for its tasks.
- A **task** (`T1`, ...) belongs to one plan. Ids count up across the whole project, not per plan.

A task's spec fields:

| Field | Meaning |
|---|---|
| `title` | One line |
| `kind` | `plan`, `build`, `grill`, `review` or `external` (below) |
| `body` | Markdown spec, including the narrative acceptance criteria |
| `acceptance` | Structured acceptance checks (below); build tasks should have at least one `command` check |
| `depends_on` | Ids of tasks that must be `done` first (may be in other plans) |
| `priority` | Higher runs first (default 0) |
| `estimate` | Relative size, 1 = typical |
| `scope` | Write scope: globs such as `packages/api/**`; empty = the plan's default, or anywhere |
| `model`, `effort`, `agent` | Optional per-task model (`haiku`, `opus`, ...), reasoning effort (`low` to `max`) and agent profile from `[agents.<name>]` |

Each acceptance check has an `id` (unique in the task: letters, digits, `.`, `_`, `-`), a `kind`, an
optional `description`, a `command` (command checks only) and `required` (default `true`, `false` for
review checks):

| Check kind | What it means |
|---|---|
| `command` | A shell command run in the worktree; exit code 0 passes. Only the merge gate's run (after rebase) counts as evidence |
| `human` | A person confirms it; `description` says what to check |
| `review` | Advisory: recorded, never satisfies `required`, so it can't be required |

Invalid checks (unknown keys, a duplicate id, a command check without a command, ...) are refused with
a message naming the check. A build task without a command check is accepted with a warning
(`acceptance_warnings` on the task in the API).

The merge gate enforces checks: a required command check that fails sends the task back for a fix, and
a required human check holds the merge until a person answers its `check` inbox item. Only a person can
waive a check, with a reason that goes to the decision log; agents can't waive or answer human checks.

Runtime fields, kept by Workgang: `status`, `session_id`, `outcome` (summary for dependants), `error`,
`fix_attempts`, `cost_usd`, `context_tokens`, `handoffs`, `tier` (model escalations), `pr_number`,
`pr_url`, `taken_over`.

## Task kinds

| Kind | What its session does | Needs the user? |
|---|---|---|
| `plan` | Breaks a goal or plan into tasks, proposed as `draft` tasks plus a review document | Approves the proposal |
| `build` | Changes code in its own worktree; its branch goes through the merge gate | Only if it asks |
| `grill` | Interviews the user until a decision is clear, and records the answers | Yes |
| `review` | Writes a markdown document for the user to approve, with inline comments | Yes |
| `external` | Waits for something outside Workgang (data from a colleague, a sign-off) | Marks it received |

In **unattended** mode only `build` and `plan` tasks start; anything that needs the user parks.

## Statuses

| Status | Meaning |
|---|---|
| `draft` | Proposed by a planning task, not yet approved |
| `blocked` | Waiting for its dependencies |
| `ready` | Runnable; the scheduler will start it when a slot, the mode and the caps allow |
| `running` | A session is working on it |
| `needs_input` | Waiting on the user: a question, a review, a permission or an error, in the inbox |
| `waiting_external` | An `external` task waiting to be marked received |
| `merging` | In the merge gate (or the reviewer) |
| `pr_open` | Landed as a pull request (`git.land = "pr"`), waiting for it to merge |
| `done` | Finished; its outcome feeds its dependants |
| `rejected` | Rejected by the user; dependants are flagged for re-planning |
| `error` | Failed (gate checks after the last fix attempt, a crash, a timeout); worktree kept |
| `cancelled` | Stopped by the user |

`done`, `rejected` and `cancelled` are terminal, but each can be reopened.

### Legal transitions

`models.TRANSITIONS` in the Workgang source is the single source of truth; anything else raises.
Only Workgang moves statuses. You ask for a change through a task action or an inbox response.

| From | To |
|---|---|
| `draft` | `blocked`, `ready`, `rejected`, `cancelled` |
| `blocked` | `draft`, `ready`, `rejected`, `cancelled` |
| `ready` | `blocked`, `running`, `waiting_external`, `error`, `rejected`, `cancelled` |
| `running` | `ready`, `needs_input`, `merging`, `error`, `done`, `rejected`, `cancelled` |
| `needs_input` | `ready`, `running`, `merging`, `error`, `done`, `rejected`, `cancelled` |
| `waiting_external` | `ready`, `done`, `rejected`, `cancelled` |
| `merging` | `ready`, `pr_open`, `error`, `done`, `cancelled` (a cancel honoured before the merge lands) |
| `pr_open` | `ready`, `error`, `done`, `rejected`, `cancelled` |
| `error` | `ready`, `running`, `merging`, `pr_open`, `done`, `rejected`, `cancelled` |
| `done` | `ready` |
| `rejected` | `draft`, `ready` |
| `cancelled` | `ready` |

The usual life of a build task: `blocked` → `ready` → `running` → `merging` → `done`. A failed gate
sends it back to `ready` with the failure as its next message, up to `gate.max_fix_attempts` times,
then to `error`. A question or a review sends it to `needs_input`, and the answer sends it back to
`ready` (or straight on, when the session was still waiting live). Rolling back a merge reopens the
task and every task merged after it (`done` → `ready`).

## The dependency graph

`depends_on` edges form a DAG; Workgang refuses a cycle. A task is `ready` once every dependency is
`done`. Among ready tasks, the scheduler picks by mode (attended mode picks tasks that need the user
first), then plan priority, task priority, critical-path length (the longest chain of dependants) and
age. Tasks whose write scopes overlap don't run at the same time (`scope.avoid_overlap`).

Each session is briefed with only: `context/global.md`, `context/standing.md`, the decision-log entries
of its plan and its dependencies, the outcomes of its dependencies, shared notes, and its own spec.
Never other sessions' transcripts. So a dependency's **outcome** is the contract between tasks.

## Write scopes

A scope lists the globs a task may change; a task inherits its plan's scope when it has none. Edits
outside it become a permission request in the inbox, and the merge gate checks the branch's real diff.
`[[gate.scoped]]` blocks in the config run extra checks when a task touches a package, and their names
are the **areas** of the ledger.

## The inbox

Everything that needs the user is an inbox item with a numeric id, a task, a type and a payload:

| Type | Raised when |
|---|---|
| `question` | A session asked (`ask_user` or Claude Code's `AskUserQuestion`) |
| `review` | A session asked for a document to be approved (`request_review`); for a `plan` task, approving it turns its drafts live |
| `permission` | A tool call was outside the allowlist, or a write was outside the scope |
| `external` | An `external` task is waiting |
| `error` | A task failed, reported a blocker, hit a budget, or got pull-request feedback |
| `check` | A required `human` acceptance check: the merge gate passed and the merge waits (`AWAITING_CHECKS`) for a person to pass, fail or waive it |

The response shapes are in the `workgang-orchestrate` skill. The answers to questions and approvals
are appended to `.workgang/context/decisions.md`.

## Notes and messages

Sessions share short **notes** with each other (`share_note`, kinds `interface`, `warning`,
`decision`, `convention`, `discovery`). A note reaches running sessions in the same plan, goes into
later briefings, and is written into the author's outcome. The user can also **message** a session
while it runs, or broadcast to every running session.

## Ledger, caps and budgets

Every session run records its cost, turns and context size; every commit that lands on main is
recorded with its task and areas. **Caps** are per mode (`attended`, `unattended`): a maximum number of
tasks and a maximum spend since the last reset. There are also per-session, per-task and daily USD
budgets. Each run gets the tightest remaining budget; a run that hits it lands in the inbox.

## Modes

- `attended`: everything runs; tasks that need the user go first.
- `unattended`: only `build` and `plan` tasks start; anything needing the user parks as `needs_input`.
- `paused`: nothing new starts.

## Where things live

| What | Where |
|---|---|
| Goals | `.workgang/goals/G*.md` (committed to main) |
| Plans | `.workgang/plans/P*/plan.md` |
| Task specs and outcomes | `.workgang/plans/P*/tasks/T*.md`, outcome under `## Outcome` |
| Project context | `.workgang/context/global.md`, `standing.md` (the user's), `decisions.md` (append-only log) |
| Review documents | `.workgang/reviews/<task>.md` |
| Settings | `.workgang/config.toml` (defaults in `workgang/config.py`) |
| Runtime state: statuses, inbox, events, notes, spend | `.workgang/state.db` (SQLite, gitignored) |
| Live snapshot | `.workgang/STATUS.md` (generated, gitignored) |
| Worktrees | `~/.workgang/worktrees/<repo>/<task>` (or `git.worktree_root`), branch `workgang/<task>` |
| Rollback points | tags `workgang/pre-<task>` on main |

A task file looks like this (front matter holds the spec fields; only non-default ones are written):

```markdown
---
id: T3
title: Implement storage
kind: build
depends_on:
- T2
scope:
- src/storage/**
model: haiku
acceptance:
- id: tests
  kind: command
  command: pytest tests/test_storage.py
  required: true
- id: schema-reviewed
  description: The table layout matches the T2 decision
  kind: human
  required: true
---

Store items in SQLite at `data/app.db`.

Acceptance criteria:
- `pytest tests/test_storage.py` passes.

## Outcome

Added `src/storage/db.py` with `save()` and `load()`.
```

Spec files are read into the database when Workgang starts, so hand edits only take effect on the next
start. `.workgang/STATUS.md` is the quickest read-only view of the current state when it exists.
