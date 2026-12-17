# Design decisions

The decisions Workgang is built on, and the ideas not built yet.

## Decisions

| Topic | Decision |
|---|---|
| Task model | Separate **kind** (plan, build, grill, review, external) from **status** |
| GUI | Local web app: Python (Starlette) backend + React/Vite frontend at localhost |
| Session access | Live structured event stream; **Take over** opens `claude --resume` in a browser terminal (ConPTY on Windows) |
| Merging | Fully automatic to main, behind rebase + test gate, with a `workgang/pre-<task>` rollback tag per merge |
| Grilling | Question queue (structured answers), live messages to a parked session, and markdown review docs with inline comments |
| Docs | GUI browses all repo markdown, with status, decision log and project context pinned |
| External data | Resolved manually in the GUI, with a note |
| Runtime | Native Windows |
| Permissions | Per-kind allowlist; refusals become inbox requests (allow once / always / deny) |
| Planning | Planner tasks propose a DAG as drafts plus a review doc; approval activates the drafts |
| Billing | Subscription or API key; concurrency cap, usage-limit pause, optional USD caps |
| Scope | One Workgang server per project repo |

## Modes

- **Attended:** human-facing tasks (grill, review) are picked first; builds keep running up to the concurrency cap.
- **Unattended:** only `build` and `plan` tasks start. Anything that needs the user parks as `needs_input` and frees its slot.
- **Paused:** nothing new starts.

Priority within a mode: plan priority, then task priority, then critical-path length (longest remaining chain of dependants), then age.

## Session lifecycle

1. Worktree `~/.workgang/worktrees/<repo>/<task>` on branch `workgang/<task>`, created from main.
2. Prompt = global context + decision log + goal + plan + sibling tasks + dependency outcomes + task spec + guidance for the kind.
3. Run through the Agent SDK with Workgang's MCP tools and a `can_use_tool` allowlist callback.
4. The session ends with one of: `complete_task`, `ask_user`, `request_review`, `report_blocked`, a refused permission, or an error. If it ends without a signal, it gets one nudge; if that fails too, the task goes to error.
5. Resuming after input sends the user's response as the next message in the same Claude session.
6. Completion: merge gate → done → outcome written into the task file → worktree removed.

## Lean sessions and live questions

- Briefings are scoped: standing decisions plus decision-log entries from the task's plan and its ancestors only, newest first within a budget.
- Handoff: from fix attempt N (default 2), or past a context-size threshold, the old session writes a handoff summary and the task continues in a fresh session.
- AskUserQuestion is intercepted in `can_use_tool` and Workgang's `ask_user` uses the same format. Both wait live for an answer from the GUI (attended mode, configurable window) before parking.

## Write scopes

Task scope (or plan default) → briefing, Edit-tool permission check (allow file / widen / deny), merge-gate diff check (catches shell writes), scheduler overlap avoidance (static-prefix comparison, conservative), and `[[gate.scoped]]` per-package checks.

## Ledger and caps

`runs` table (one row per Claude run, including handoff summaries) and `commits` table (every commit landing on main: task merges and Workgang's own). Areas come from gate groups, package roots, or the top-level dir. Caps per mode are counted from a reset timestamp. The per-run budget is the minimum of the session, task, mode-window and daily remainders, passed as `max_budget_usd`; `error_max_budget_usd` sends the task to the inbox.

## Not yet built (ideas)

- Sparse checkouts for very large monorepos (worktrees currently contain the whole repo).

- File upload for external-data tasks (currently a note).
- Multi-repo management from one server.

