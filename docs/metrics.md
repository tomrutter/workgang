# Metrics

Workgang can tell you how the work is going: how long goals take, how long work waits for you, how often the merge gate passes first time, and what an accepted task costs. Every number is worked out again from the event log each time you ask. Nothing keeps a separate counter, so the metrics always agree with the [timeline](concepts.md#timeline-and-event-export), and they survive a restart, an upgrade or a state snapshot.

```console
$ workgang metrics
Metrics from 412 events (all events); 9 tasks, 7 accepted
  goal to completion      1 goals done, mean 3.2h, median 3.2h (1 still open)
  waiting for humans      41.0m over 5 answered items, median 6.5m; 1 open
  agent execution         1.9h over 14 runs, mean 8.1m
  merge queue wait        6.4m over 10 waits, mean 38s, max 2.1m
  first-pass gate success 71% (5/7)
  mean repair attempts    0.43 (3 over 7 tasks)
  rework rate             14% (1/7)
  cost per accepted task  $1.84 (total $12.90)
  integration failures    17% (1/6 candidates)
  cancelled or abandoned  11% (1 cancelled, 0 abandoned of 9)
```

- `workgang metrics --json` prints the full document, with the per-goal rows and the breakdown of waiting time by inbox item type.
- `--goal G1` keeps only one goal's tasks. Integration candidates count when they carry one of its tasks.
- `--since 7d` (also `12h`, `30m`, `2w`, an ISO date such as `2026-12-01`, or a Unix time) keeps only events from then on. A time span counts only when both its start and its end fall in the window.
- `GET /api/metrics` returns the same JSON, with `?goal=` and `?since=` as query parameters. It's read-only, so it needs no control key. An unreadable `since` is a 400 error.

The command reads `state.db` directly, so it's safe to run beside `workgang serve`.

## Definitions

A task is **accepted** when its latest status is `done`. Times are in seconds in the JSON. Every duration block has `count`, `total_s`, `mean_s`, `median_s` and `max_s`. A rate is `null` when there is nothing to divide by, so you never get a made-up 0%.

| Metric | JSON key | How it's worked out |
|---|---|---|
| Goal to completion | `goal_completion` | Per goal: from the goal's first event to the last status change of its tasks, once every task it has events for is `done`, `rejected` or `cancelled` and at least one is `done`. Open goals are listed with `complete: false` and `elapsed_s` so far. Tasks without any event yet aren't known to the log. |
| Time waiting for humans | `human_wait` | Per inbox item (questions, permissions, reviews, plan approvals, human checks, errors): from the `inbox` event that opened it to the one that closed it, whether it was answered or superseded. `open` and `open_age_s` cover items still waiting. `by_type` splits it by item type. |
| Agent execution time | `agent_execution` | Per agent run: from the session's `started` event to its `completed`, `failed` or `interrupted` event. Runs are told apart by their run id. `unfinished` counts runs with no end event, for example after a crash. |
| Merge-queue wait | `merge_queue_wait` | Time spent queued, not validating. From the task's move to `merging` to its `merge_start` (waiting for the merge lock), plus, with integration checks on, from the task's `AWAITING_INTEGRATION` step to the integration candidate that includes it. |
| First-pass gate success rate | `first_pass_gate` | Of the tasks that got a task-gate verdict, the share whose first verdict was a pass: the validation step passed, or the task landed or opened its pull request before any `gate_failed` event. Integration failures don't count here. |
| Mean repair attempts | `repair_attempts` | `gate_failed` events (task gate and integration) per task that reached the gate. Each one sent the task back for a fix. |
| Rework rate | `rework` | Of the tasks that reached `done`, the share that later left it, for example reopened by a rollback. |
| Cost per accepted task | `cost` | Total agent cost in scope divided by the number of accepted tasks. Failed and cancelled work is included in the total, because you paid for it. A run's cost is the last cumulative `usage` figure its session reported. `accepted_tasks_usd` is the accepted tasks' own spend, and `unknown_cost_runs` counts runs whose agent reports no cost. |
| Integration failure rate | `integration` | Of the integration candidates that got a verdict, the share that failed their checks. A run in which main itself failed the baseline is counted separately as `main_red`, because no candidate was at fault. |
| Cancelled or abandoned share | `cancelled_abandoned` | Of the tasks that finished, the share whose final status is `cancelled` (cancelled) or `rejected` (abandoned). Drafts rejected or cancelled at plan review are left out and counted as `rejected_drafts`. |

The session transcript (assistant text, tool calls) is never read. Databases from before 0.3 recorded session cost in `result` events; that cost counts towards the total, but those sessions have no execution time.
