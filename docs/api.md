# HTTP API

`workgang serve` answers a JSON API at `http://127.0.0.1:8765/api/v1` (the host and port come from `[server]` in
`.workgang/config.toml`). The web UI, the `workgang` CLI (when a server is running) and Workgang's MCP server all
use the same operations, so anything they do, a script can do too.

- **Schema.** `GET /api/v1/openapi.json` returns an OpenAPI 3.1 document for the running version. The same document
  is committed as [`openapi.json`](openapi.json), and a test fails if the two differ, so it is always current.
- **Version.** `GET /api/v1/ping` and `GET /api/v1/status` return `"api_version": 1`.

```bash
WG=http://127.0.0.1:8765/api/v1
KEY=...   # the control key `workgang serve` printed
curl -s $WG/status | head -c 300
curl -s "$WG/tasks?status=ready,running&plan=P2"
curl -s -X POST $WG/inbox/4/respond -H "X-Workgang-Token: $KEY" \
     -H 'Content-Type: application/json' -d '{"response": {"verdict": "approve"}}'
```

## Signing requests

- **Reading** (`GET`) needs nothing on loopback without a token. With a `server.token` (or a paired device), send it
  in the `X-Workgang-Token` header or as `Authorization: Bearer <token>`.
- **Changing anything** (every other method) needs this run's **control key**, which `workgang serve` prints at
  start, or the server token, in `X-Workgang-Token`. Sessions never get the key, so they can't approve their own
  requests. See [Security profiles](security-profiles.md) and [Configuration](configuration.md#the-web-server).
- Changes must send `Content-Type: application/json`, and are refused (403) from another web origin or with an
  unknown `Host` header.
- A paired phone may not do the operations marked *desktop only*: they answer `403 desktop_only`.
- `?token=` in a URL is refused: URLs end up in browser history and logs.

## Errors

Every `/api/v1` error has the same shape:

```json
{ "error": { "code": "not_found", "message": "no task T99", "details": { "kind": "task", "id": "T99" } } }
```

The `code` is part of the contract; the `message` is for people and may change in any release. New codes may be
added: treat a code you don't know by its HTTP status (4xx: your request, 5xx: the server).

| Code | HTTP | CLI exit | When |
|---|---|---|---|
| `bad_request` | 400 | 2 | Malformed JSON, a wrong type, a missing or unknown field (`details.field`) |
| `not_found` | 404 | 3 | Unknown task, plan, goal, inbox item, grant or rollback point (`details.kind`, `details.id`) |
| `invalid_transition` | 409 | 4 | The task's status doesn't allow it |
| `conflict` | 409 | 4 | Already answered, the task is running, a dependency cycle, a merge in progress |
| `no_open_item` | 409 | 4 | A review or plan decision found nothing waiting |
| `ambiguous` | 409 | 4 | More than one candidate (`details.candidates`) |
| `refused` | 422 | 4 | A policy refused it: write scope, caps, a check only a person may decide |
| `unauthorised` | 401 | 5 | The token or control key is missing or wrong |
| `forbidden_origin` | 403 | 5 | The Host, Origin or Content-Type check failed |
| `desktop_only` | 403 | 5 | Only the computer running Workgang may do this |
| `server_not_running` | 503 | 6 | The operation needs a running `workgang serve` |
| `unsupported` | 501 | 6 | The task's agent backend lacks the capability |
| `internal` | 500 | 1 | Anything unexpected; the server logs it |

The CLI prints the same object with `--json`, and otherwise `error: <message>` with the exit status above. MCP tool
errors carry it as their text.

## Lists and pagination

Event lists can grow without limit, so they page with an id cursor: `?after=<event id>&limit=<n>` (default 200,
at most 1000). The response has `items` and `next_after`, which is `null` when there is nothing more. Other lists
(tasks, inbox, notes, the ledger) return everything as `{"items": [...]}`. `limit` and `after` are reserved on every
list so that paging can be added later without a breaking change.

## Compatibility policy

The API follows the same rules as the [file formats](compatibility.md), on purpose.

**What is versioned:** the HTTP API under `/api/v1`, the MCP tool names and argument schemas, the `--json` output of
CLI commands, the error codes, the export format (its `api_version` field) and webhook payloads. Human-readable CLI
output, the UI-only routes (`/api/docs*`, `/api/pair`, `/api/session`, `/api/devices*`, `/ws/term`) and error
messages are not.

**Additive changes may come in any minor release:** new operations, new optional request fields, new response
fields, new values in response enums (task status, event types, inbox types) and new error codes. Clients must
ignore fields they don't know and cope with enum values they don't know. Requests are strict the other way round:
an unknown request field is a `400 bad_request`, so a typo never passes silently.

**Breaking changes** (removing or renaming a field or operation, changing a type, a new required request field, a
changed meaning) happen only under a new version path, `/api/v2`. From 0.3 on, the old version is served alongside
the new one for at least one minor release, answers with `Deprecation: true` and a `Sunset` date, and the change is
announced in the changelog. Patch releases never change the API. From 1.0, a breaking change also needs a major
release.

**Coupling with file formats.** The API exposes what the specs hold (`deadline`, `acceptance`, ...). A schema bump
that adds a field adds it to the API in the same release. An API version bump never forces a file-format bump, or
the other way round.

### Legacy `/api/...` paths

The unversioned paths that Workgang 0.2 served (`/api/state`, `/api/tasks/{id}/action`, `PUT /api/settings`, ...)
stay as aliases of the v1 operations for the rest of 0.x, listed in the table below. They differ from v1 in three
ways: errors come back as `{"error": "<message>"}`, unknown fields are ignored rather than refused, and lists
come back bare rather than as `{"items": [...]}`. Every legacy response carries `Deprecation: true`. They will be
removed at 1.0, announced in the changelog one minor release ahead. New scripts should use `/api/v1`.

## Live events

`WS /ws/events` streams events as they happen. The first message is `{"type": "hello", "data": <status>}`; each
message after it is one event, in the shape of the `Event` schema. Browsers can't set headers on a WebSocket, so a
token travels as `?token=` there.

## Operations

Generated from the operation registry in `src/workgang/service.py`; a test keeps it in step.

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

## Changing the API (for contributors)

Operations are declared once, in `OPERATIONS` in `src/workgang/service.py`; the routes, this table, the OpenAPI
document and the MCP tool schemas come from it. After a deliberate change, regenerate the committed files with

```bash
WORKGANG_UPDATE_API_DOCS=1 python -m pytest -q tests/test_server.py -k api_schema
```

and check the diff against the policy above: a removal or a type change needs `/api/v2`.
