---
name: workgang-orchestrate
description: Inspect and drive a Workgang-led project from a Claude Code session - read the board, answer or route inbox items, retry, message, reject or reopen tasks, change the mode and caps, and roll back merges, through the workgang CLI or the HTTP API of a running `workgang serve`. Use when the user asks what Workgang is doing, what is waiting on them, or to act on tasks in a repository that has a .workgang/ folder.
---

# Driving a Workgang project

Workgang owns the project's state. You read it and ask Workgang to change it; you never edit
`.workgang/state.db`, move task statuses yourself, or touch `workgang/*` branches, worktrees or
`workgang/pre-*` tags. For what the statuses, kinds and inbox types mean, see the `workgang-model`
skill. To create goals, plans and tasks, see `workgang-plan`.

## First: are you inside a Workgang task?

If you have tools named `mcp__workgang__complete_task`, `ask_user` or `propose_tasks`, or your working
directory is a worktree on a `workgang/T*` branch, you are a session that Workgang started for one
task. Then this skill is not for you: follow your briefing, and finish with `complete_task`,
`ask_user`, `request_review` or `report_blocked`. Don't create, answer or change other tasks.

## Use the Workgang MCP tools when you have them

The Workgang plugin (or `claude mcp add workgang -- workgang mcp`) gives you MCP tools whose names
end in `status`, `list_tasks`, `get_task`, `inbox`, `notes`, `respond`, `create_goal`, `create_plan`,
`create_task`, `edit_task`, `task_action`, `set_mode`, `init_project`, `migrate_inventory` and
`migrate_apply` (see the `workgang-migrate` skill). Prefer them to the CLI and
curl: each call goes to the running `workgang serve` when there is one and to the project directly when
there isn't, so the next section is handled for you. Start with `status`. The rules below still apply:
inbox answers come from the user, and `task_action` rejects, cancels and reopens only on their say-so.

## Find out whether Workgang is serving

`workgang serve` runs the scheduler and the web GUI in one process; its live sessions, live question
waits and merge lock live in that process. Check before you change anything:

```bash
curl -s http://127.0.0.1:8765/api/v1/ping
```

The host and port come from `[server]` in `.workgang/config.toml` (default `127.0.0.1:8765`). If it
has a `token`, send it as the `X-Workgang-Token` header. Every change through the API (anything but
`GET`) needs the **control key** `workgang serve` printed at start, in that same header: ask the user
for it (or for `WORKGANG_CONTROL_KEY` to be set for the CLI), and never go looking for it.

- **Serving:** read with either the CLI or the API, but make every change through the HTTP API (see
  [http-api.md](http-api.md)). A CLI command opens its own engine on the same database, and that
  engine can't see the server's running sessions. Never start `workgang run` or a second
  `workgang serve` on the same repo.
- **Not serving:** use the CLI. Nothing runs until the user starts `workgang serve` (or
  `workgang run` for a headless pass); don't start either unless the user asks, because sessions
  spend money.

All CLI commands take `--repo PATH` (default: the current directory).

## Read the board

| Question | CLI | API |
|---|---|---|
| Everything at a glance | `workgang status` | `GET /api/v1/status` |
| Full detail as JSON | `workgang status --json` | `GET /api/v1/status` |
| What waits on the user | `workgang inbox` | `GET /api/v1/inbox` |
| One task, with events and sessions | (read its spec file) | `GET /api/v1/tasks/T3`, `/api/v1/tasks/T3/events` |
| A build task's diff | `git diff main...workgang/T3` | `GET /api/v1/tasks/T3/diff` |
| Notes between sessions | | `GET /api/v1/notes?plan=P1` |
| Spend | | `GET /api/v1/ledger/costs`, `GET /api/v1/caps` |
| Is the setup healthy | `workgang doctor` | `GET /api/v1/doctor` |

`.workgang/STATUS.md` is a generated readable snapshot. A task's finished outcome is under
`## Outcome` in `.workgang/plans/P*/tasks/T*.md`, and the reasoning behind past answers is in
`.workgang/context/decisions.md`.

When you report on the board, lead with what needs the user (open inbox items and `error` tasks),
then what is running, then what is next. Mention spend against the caps when they are close.

## The inbox belongs to the user

Questions, reviews and permission requests are the user's decisions. Show them the item and its
options, then respond with **their** answer. Don't answer, approve or grant on your own judgment,
and don't pick an option because it looks safe. You may draft a suggested answer for them to accept.

Respond with `workgang respond <item> '<json>'` or `POST /api/v1/inbox/<item>/respond` with
`{"response": <json>}`, where `<json>` is:

| Item type | Response |
|---|---|
| `question` | `{"answers": {"q1": "SQLite", "q2": ["CSV", "Parquet"]}, "text": "optional note"}`. Keys are the question ids from the payload (or the question text); a multi-select answer is a list; free text is allowed |
| `review` | `{"verdict": "approve"}`, `{"verdict": "changes", "text": "what to change"}` or `{"verdict": "reject"}`. Approving a `plan` task's review turns its draft tasks live |
| `permission` | `{"decision": "once"}`, `"always"` (for every task of this kind), `"deny"`, or for an out-of-scope write `"widen"` with an optional `"pattern": "packages/api/**"` |
| `external` | `{"note": "what arrived and where it is"}` |
| `error` | `{"action": "retry", "text": "hint for the session"}`, or `"restart"`, `"reject"`, `"cancel"` |
| `check` | The user answers these themselves (`{"verdict": "pass"}`, `"fail"` or `"waive"` with a `"reason"`) in the Workgang inbox or with `workgang respond` / `workgang waive`. The `respond` tool refuses them, and any waiver, because only a person may decide acceptance checks |

A question answered while its session is still waiting live (attended mode) goes straight back into
that session, which only works through the server's API.

## Act on a task

`POST /api/v1/tasks/<id>/<action>` with `{"text": "..."}`:

| Action | Effect |
|---|---|
| `message` | Send `text` to the session (live if running, otherwise when it next runs) |
| `retry` | Re-run a failed task in the same session, with `text` as a hint |
| `restart` | Fresh session, same worktree |
| `resolve` | Mark an `external` task received, `text` as its outcome |
| `widen` | Add the globs in `text` to the task's write scope (and merge, if it failed on scope) |
| `reopen` | Send a finished task back to `ready` with a fresh session |
| `reject` / `cancel` | Stop it, remove its worktree; dependants are flagged |

Reject, cancel and reopen throw work away or redo it, so confirm with the user first. To steer every
running session at once (say, "main changed, rebase before you finish"), use
`POST /api/v1/broadcast` with `{"text": "..."}`.

## Mode, concurrency and money

- Mode: `workgang mode attended|unattended|paused`, or `PUT /api/v1/mode` with `{"mode": "..."}`
  (`POST /api/v1/pause` and `POST /api/v1/resume` for short).
- Concurrency: `PUT /api/v1/parallel` with `{"max_parallel": 3}`.
- Caps: `PUT /api/v1/caps` with `{"mode": "unattended", "max_tasks": 10, "max_usd": 5}`; reset with
  `POST /api/v1/caps/reset` and `{"mode": "unattended"}`. Session budget:
  `{"session_budget_usd": 1.5}`.

Raising caps, budgets or concurrency spends the user's money, so only do it when they ask.

## Roll back

`GET /api/v1/rollback` lists rollback points; `POST /api/v1/rollback` with `{"task_id": "T3"}` resets main to
before T3's merge and reopens T3 and every task merged after it. This rewrites the local main branch:
only on the user's explicit request, and never in pull-request mode (`git.land = "pr"`), where the
user reverts the pull request on GitHub instead.

## Working in the repo beside Workgang

- Workgang commits its own records (task files, decisions, reviews) to main and fast-forwards main
  when a task merges. Don't commit to main or rebase it while tasks are `merging`; if you must change
  main, pause Workgang first (`paused` mode), and tell running sessions with a broadcast afterwards.
- Edits to `.workgang/` spec files are only read on the next start of Workgang. While it is serving,
  change specs with `PATCH /api/v1/tasks/<id>` or `PATCH /api/v1/plans/<id>` instead.
- `.workgang/context/standing.md` is the user's standing guidance for every session; edit it only
  when they ask.
