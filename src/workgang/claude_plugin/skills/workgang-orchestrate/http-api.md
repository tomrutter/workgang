# Workgang HTTP API

`workgang serve` exposes this JSON API on `http://127.0.0.1:8765` by default (host and port from
`[server]` in `.workgang/config.toml`). If a token is set, send it as the `X-Workgang-Token` header,
a `?token=` query parameter, or the `workgang_token` cookie. Errors come back as
`{"error": "..."}` with status 400 (or 404 for an unknown task). Requests that change state must send
`Content-Type: application/json`; they, and requests to an unknown host name or from another web
origin, are refused with 403.

```bash
WG=http://127.0.0.1:8765
curl -s $WG/api/state
curl -s -X POST $WG/api/inbox/4/respond -H 'Content-Type: application/json' -d '{"verdict": "approve"}'
```

## Reading

| Endpoint | Returns |
|---|---|
| `GET /api/state` | Snapshot: `mode`, `max_parallel`, `running`, `capacity`, `paused_until`, `spend_today`, `spend_total`, `warnings`, `goals` (with progress), `plans`, `tasks` (with `critical_path`, `is_running`, `live_question`, `effective_scope`, `effective_model`, `effective_effort`), `progress`, `inbox_count`, `caps`, `config` |
| `GET /api/activity` | The last 100 events across the project |
| `GET /api/tasks/{id}` | `task`, `events`, `inbox`, `comments`, `worktree`, `drafts`, `runs` (sessions), `commits`, `grants`, `notes`, `queued_mail` |
| `GET /api/tasks/{id}/events?after=N` | The task's event stream |
| `GET /api/tasks/{id}/diff` | The task branch's diff against main (text) |
| `GET /api/tasks/{id}/review?path=...` | A review document from the task's worktree (text) |
| `GET /api/inbox` | Open inbox items, each with a short `task` summary; `?all` includes closed ones |
| `GET /api/notes?plan=P1&task=T3&limit=300` | Notes shared between sessions |
| `GET /api/settings` | Mode, concurrency, the full config, granted permissions |
| `GET /api/caps` | Caps and what's used, per mode, and the session budget |
| `GET /api/ledger/costs` | Spending by day, area, task and mode |
| `GET /api/ledger/commits?limit=300` | Commits that landed on main, grouped by task merge |
| `GET /api/rollback` | Rollback points (`workgang/pre-<task>` tags) |
| `GET /api/doctor` | Setup checks |
| `GET /api/docs`, `GET /api/docs/file?path=...` | Markdown files in the repo, and one file's text |
| `WS /ws/events` | Live events; the first message is `{"type": "hello", "data": <snapshot>}` |

## Creating and editing

| Endpoint | Body |
|---|---|
| `POST /api/goals` | `{"title", "body", "auto_plan": true}`; `auto_plan` adds a plan and a planning task |
| `POST /api/plans` | `{"goal_id", "title", "body", "with_planner": true, "scope": ["packages/api/**"]}` |
| `POST /api/tasks` | `{"plan_id", "title", "kind": "build", "body", "depends_on": ["T1"], "estimate": 1.0, "priority": 0, "scope": [...], "model", "effort", "agent", "acceptance": [{"id": "tests", "kind": "command", "command": "pytest -q", "required": true}]}`. Invalid checks get a 400 naming the check; the returned task has `acceptance_warnings` (e.g. a build task with no command check) |
| `PATCH /api/plans/{id}` | Any of `title`, `body`, `priority`, `scope` |
| `PATCH /api/tasks/{id}` | Any of `title`, `body`, `depends_on`, `estimate`, `priority`, `kind`, `scope`, `model`, `effort`, `agent`, `acceptance` (the whole list; `[]` clears it). A dependency cycle or an invalid check is refused |

Each creation or edit is committed to main as a spec file.

## Acting

| Endpoint | Body |
|---|---|
| `POST /api/inbox/{id}/respond` | The response for the item's type (see SKILL.md) |
| `POST /api/tasks/{id}/action` | `{"action": "retry" \| "restart" \| "message" \| "resolve" \| "widen" \| "reopen" \| "reject" \| "cancel", "text": "..."}` |
| `POST /api/tasks/{id}/message` | `{"text"}`; returns `{"delivery": "live" \| "queued"}` |
| `POST /api/broadcast` | `{"text", "task_ids": [...]}`; no `task_ids` = every running session |
| `POST /api/tasks/{id}/comments` | `{"body", "quote"}`: an inline comment on the task's review document |
| `PUT /api/settings` | Any of `{"mode", "max_parallel", "clear_pause": true}` |
| `PUT /api/caps` | `{"mode", "max_tasks", "max_usd"}` and/or `{"session_budget_usd"}` |
| `POST /api/caps/reset` | `{"mode"}` |
| `POST /api/rollback` | `{"task_id"}`; returns the reopened task ids |
| `POST /api/prs/poll` | Check open pull requests now (`git.land = "pr"`) |
