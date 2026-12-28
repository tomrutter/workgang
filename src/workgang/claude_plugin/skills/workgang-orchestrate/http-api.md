# Workgang HTTP API (v1)

`workgang serve` exposes this JSON API under `http://127.0.0.1:8765/api/v1` by default (host and port
from `[server]` in `.workgang/config.toml`). The full reference, with the compatibility policy, is
`docs/api.md` in the Workgang repository; `GET /api/v1/openapi.json` returns the OpenAPI document for
the running version.

- **Reading** (`GET`) needs nothing on loopback. If the server has a token, send it as the
  `X-Workgang-Token` header (or `Authorization: Bearer`).
- **Changing anything** needs the **control key** that `workgang serve` printed when it started (or
  the server token) in `X-Workgang-Token`. Without it a change is refused with 401 `unauthorised`.
  Only the user has the key: ask them for it, and never look for it in files or process lists.
- Changes must send `Content-Type: application/json`. Requests from another web origin or to an
  unknown host name are refused with 403.
- Unknown request fields are refused (400), so a typo never passes silently. Responses may gain
  fields: ignore the ones you don't know.

```bash
WG=http://127.0.0.1:8765/api/v1
curl -s $WG/status | head -c 300
curl -s -X POST $WG/inbox/4/respond -H "X-Workgang-Token: $KEY" \
     -H 'Content-Type: application/json' -d '{"response": {"verdict": "approve"}}'
```

## Errors

```json
{ "error": { "code": "not_found", "message": "no task T99", "details": { "kind": "task", "id": "T99" } } }
```

Act on `code`, not `message`: `bad_request` (400), `unauthorised` (401), `forbidden_origin` and
`desktop_only` (403), `not_found` (404), `invalid_transition`, `conflict`, `no_open_item` and
`ambiguous` (409), `refused` (422), `internal` (500), `unsupported` (501), `server_not_running` (503).
A code you don't know counts by its HTTP status.

## Request bodies worth knowing

- `POST /api/v1/inbox/{item_id}/respond`: `{"response": {...}, "apply_to": [13], "standing": ""}`.
  The response depends on the item type (see SKILL.md); `apply_to` answers linked items the same way.
- `POST /api/v1/tasks`: `{"plan_id", "title", "kind": "build", "body", "depends_on": ["T1"],
  "estimate": 1.0, "priority": 0, "scope": [...], "model", "effort", "agent", "deadline": "2027-01-15",
  "acceptance": [{"id": "tests", "kind": "command", "command": "pytest -q", "required": true}]}`.
  Each creation or edit is committed to main as a spec file.
- `POST /api/v1/tasks/{task_id}/cancel` and the other task actions (`retry`, `restart`, `reopen`,
  `reject`, `resolve`, `widen`, `message`): `{"text": "..."}` (a hint, an outcome, globs or a message,
  depending on the action).
- `GET /api/v1/tasks/{task_id}/events?after=N&limit=200`: pages with `next_after`.
- `WS /ws/events`: live events; the first message is `{"type": "hello", "data": <status>}`.

## Every operation

The legacy `/api/...` paths still work for the rest of 0.x (errors as `{"error": "<message>"}`, lists
bare), but use `/api/v1`.

<!-- BEGIN generated: operations (tests/test_server.py) -->
| Endpoint | Operation | Arguments (`?` = optional) | What it does | Legacy alias (0.x) |
|---|---|---|---|---|
| `GET /api/v1/ping` | `project.ping` |  | API version, Workgang version and the project's folder. |  |
| `GET /api/v1/status` | `project.status` |  | The board: mode, running tasks, goals, plans, every task with its schedule reason and gates, caps and spend. | `GET /api/state` |
| `GET /api/v1/tasks` | `tasks.list` | `status`?, `plan`?, `kind`? | Tasks, optionally filtered by status, plan or kind. |  |
| `GET /api/v1/tasks/{task_id}` | `tasks.get` | `events`? | One task in full: spec, status, inbox items, runs, commits, notes, merge operations, evidence and its latest events. | `GET /api/tasks/{id}` |
| `GET /api/v1/tasks/{task_id}/events` | `tasks.events` | `after`?, `limit`? | A task's events after an event id. | `GET /api/tasks/{id}/events` |
| `GET /api/v1/tasks/{task_id}/timeline` | `tasks.timeline` | `after`?, `all`? | A task's timeline from the event log (all: with the session transcript). | `GET /api/tasks/{id}/timeline` |
| `GET /api/v1/tasks/{task_id}/diff` | `tasks.diff` |  | The task branch's diff. | `GET /api/tasks/{id}/diff` |
| `GET /api/v1/tasks/{task_id}/review` | `tasks.review_doc` | `path` | A review document from the task's worktree or main. | `GET /api/tasks/{id}/review` |
| `GET /api/v1/events` | `events.recent` | `limit`? | The newest events of the whole project. | `GET /api/activity` |
| `GET /api/v1/inbox` | `inbox.list` | `all`? | Inbox items (all: answered ones too), with triage and links. | `GET /api/inbox` |
| `GET /api/v1/inbox/{item_id}` | `inbox.get` |  | One inbox item. | `GET /api/inbox/{id}` |
| `GET /api/v1/notes` | `notes.list` | `plan`?, `task`?, `limit`? | Notes sessions shared with each other. | `GET /api/notes` |
| `GET /api/v1/settings` | `settings.get` |  | Mode, parallel sessions and the config (secrets redacted). | `GET /api/settings` |
| `GET /api/v1/caps` | `caps.get` |  | Spending caps for both modes and the session budget. | `GET /api/caps` |
| `GET /api/v1/ledger/costs` | `ledger.costs` |  | Spend by area, task and day. | `GET /api/ledger/costs` |
| `GET /api/v1/ledger/commits` | `ledger.commits` | `limit`? | Commits on main, newest first. | `GET /api/ledger/commits` |
| `GET /api/v1/metrics` | `metrics.get` | `goal`?, `since`? | Operational metrics from the event log. | `GET /api/metrics` |
| `GET /api/v1/rollback` | `rollback.points` |  | Rollback points (tags before each landing). | `GET /api/rollback` |
| `GET /api/v1/doctor` | `doctor.run` |  | Readiness checks (git, agent, auth, gate, UI). | `GET /api/doctor` |
| `GET /api/v1/agents` | `agents.list` |  | Configured agents and their capabilities. | `GET /api/agents` |
| `GET /api/v1/integration` | `integration.get` |  | The integration stage: queue, open and failed candidates. | `GET /api/integration` |
| `GET /api/v1/grants` | `grants.list` | `all`?, `task`? | Permission grants. | `GET /api/grants` |
| `GET /api/v1/export` | `project.export` | `task`?, `transcripts`? | Run status, events and evidence as one JSON document, secrets redacted and prompt bodies replaced by a size and hash. |  |
| `GET /api/v1/openapi.json` | `api.schema` |  | This API's OpenAPI document. |  |
| `POST /api/v1/goals` | `goals.create` | `title`, `body`?, `auto_plan`? | Create a goal (with auto_plan, also a plan and a planning task). | `POST /api/goals` |
| `POST /api/v1/plans` | `plans.create` | `goal_id`, `title`, `body`?, `with_planner`?, `scope`? | Create a plan under a goal. | `POST /api/plans` |
| `PATCH /api/v1/plans/{plan_id}` | `plans.edit` | `title`?, `body`?, `priority`?, `scope`? | Change a plan. | `PATCH /api/plans/{id}` |
| `POST /api/v1/plans/{plan_id}/approve` | `plans.approve` | `text`? | Approve the tasks the plan's planning task proposed. |  |
| `POST /api/v1/plans/{plan_id}/reject` | `plans.reject` | `text`? | Reject the tasks the plan's planning task proposed. Destructive. |  |
| `POST /api/v1/tasks` | `tasks.create` | `plan_id`, `title`, `body`?, `kind`?, `depends_on`?, `estimate`?, `priority`?, `scope`?, `model`?, `effort`?, `agent`?, `deadline`?, `acceptance`?, `sizing`?, `produces`?, `consumes`? | Add a task to a plan. | `POST /api/tasks` |
| `PATCH /api/v1/tasks/{task_id}` | `tasks.edit` | `title`?, `body`?, `kind`?, `depends_on`?, `estimate`?, `priority`?, `scope`?, `model`?, `effort`?, `agent`?, `deadline`?, `acceptance`?, `sizing`?, `produces`?, `consumes`? | Change a task's spec fields. | `PATCH /api/tasks/{id}` |
| `POST /api/v1/tasks/{task_id}/action` | `tasks.action` | `action`, `text`? | Act on a task (the action in the body). Destructive. | `POST /api/tasks/{id}/action` |
| `POST /api/v1/tasks/{task_id}/retry` | `tasks.retry` | `text`? | Retry the task (text: a hint). |  |
| `POST /api/v1/tasks/{task_id}/restart` | `tasks.restart` | `text`? | Restart with a fresh session. Destructive. |  |
| `POST /api/v1/tasks/{task_id}/reopen` | `tasks.reopen` | `text`? | Reopen a finished task. |  |
| `POST /api/v1/tasks/{task_id}/reject` | `tasks.reject` | `text`? | Reject the task. Destructive. |  |
| `POST /api/v1/tasks/{task_id}/cancel` | `tasks.cancel` | `text`? | Cancel the task. Destructive. |  |
| `POST /api/v1/tasks/{task_id}/resolve` | `tasks.resolve` | `text`? | Resolve an external task (text: the outcome). |  |
| `POST /api/v1/tasks/{task_id}/widen` | `tasks.widen` | `text`? | Add the globs in text to the write scope. |  |
| `POST /api/v1/tasks/{task_id}/message` | `tasks.message` | `text` | Send text to the task's session. | `POST /api/tasks/{id}/message` |
| `POST /api/v1/tasks/{task_id}/review` | `tasks.review` | `verdict`, `text`? | Decide the task's open review. |  |
| `POST /api/v1/tasks/{task_id}/comments` | `tasks.comment` | `body`, `quote`? | Comment on a task. | `POST /api/tasks/{id}/comments` |
| `POST /api/v1/tasks/{task_id}/checks/{check_id}/waive` | `checks.waive` | `reason`, `by`? | Waive an acceptance check (a person only; the reason is logged). | `POST /api/tasks/{id}/checks/{check}/waive` |
| `POST /api/v1/broadcast` | `tasks.broadcast` | `text`, `task_ids`? | Send text to every running session (or those listed). | `POST /api/broadcast` |
| `POST /api/v1/tasks/{task_id}/takeover_end` | `takeover.end` | `action`?, `text`? | End a terminal take-over. Desktop only. | `POST /api/tasks/{id}/takeover_end` |
| `POST /api/v1/inbox/{item_id}/respond` | `inbox.respond` | `response`, `apply_to`?, `standing`? | Answer an inbox item. | `POST /api/inbox/{id}/respond` |
| `POST /api/v1/inbox/link` | `inbox.link` | `items` | Link inbox items. | `POST /api/inbox/link` |
| `POST /api/v1/inbox/{item_id}/unlink` | `inbox.unlink` |  | Take an item out of its link group. | `POST /api/inbox/{id}/unlink` |
| `PUT /api/v1/mode` | `project.set_mode` | `mode` | Set the scheduling mode. | `PUT /api/settings` |
| `POST /api/v1/pause` | `project.pause` |  | Pause: no new sessions start. |  |
| `POST /api/v1/resume` | `project.resume` | `mode`? | Resume (attended unless mode says otherwise) and clear a rate-limit pause. |  |
| `POST /api/v1/clear_pause` | `project.clear_pause` |  | Clear a rate-limit pause. | `PUT /api/settings` |
| `PUT /api/v1/parallel` | `project.set_parallel` | `max_parallel` | Set how many sessions run at once. Desktop only. | `PUT /api/settings` |
| `PUT /api/v1/caps` | `caps.update` | `mode`?, `max_tasks`?, `max_usd`?, `session_budget_usd`? | Change a mode's caps and/or the session budget. Desktop only. | `PUT /api/caps` |
| `POST /api/v1/caps/reset` | `caps.reset` | `mode` | Reset a mode's cap counters. Desktop only. | `POST /api/caps/reset` |
| `POST /api/v1/rollback` | `rollback.run` | `task_id` | Move main back to just before the task landed and reopen it and everything after it. Destructive. Desktop only. | `POST /api/rollback` |
| `POST /api/v1/prs/poll` | `prs.poll` |  | Check open pull requests now. | `POST /api/prs/poll` |
| `POST /api/v1/grants/{grant_id}/revoke` | `grants.revoke` | `by`?, `reason`? | Revoke a permission grant. | `POST /api/grants/{id}/revoke` |
<!-- END generated: operations -->
