---
name: workgang-plan
description: Plan work for Workgang - turn what the user wants into a goal, plans and a dependency graph of build, grill, review and external tasks with acceptance criteria and write scopes, then add them through the workgang CLI or HTTP API, or hand the breakdown to a Workgang planning task. Use when the user wants to give Workgang new work, add or restructure tasks, or check a proposed plan in a repository with a .workgang/ folder.
---

# Planning work for Workgang

A good plan is a graph of small, independent tasks whose outcomes are the only thing passed between
them. Read the `workgang-model` skill first if you don't know Workgang's goals, plans, tasks and kinds.
If you are a session that Workgang started for a planning task, follow your briefing and use
`propose_tasks`; this skill is for a session that plans on the user's behalf from outside.

## Choose who breaks the work down

1. **Let Workgang plan (the default).** `workgang goal "Title" --body "What and why"` creates the goal,
   a plan and a `plan` task. When it runs, the planning session reads the code, may ask the user
   questions, writes `.workgang/reviews/<task>.md` with a diagram of the graph, and proposes `draft`
   tasks. The user approves the review in the inbox, and the drafts go live. Your job is a clear goal
   body: the outcome, constraints, what's out of scope, and how to tell it's done.
2. **Plan it yourself, with the user.** When the user wants the breakdown now, or the work is small,
   create the goal and plan without a planner, then add the tasks:

   ```bash
   workgang goal "Export reports" --no-plan --body "..."              # prints G4 created
   workgang plan G4 "CSV and Parquet export" --no-plan --scope "src/export/**" --body "..."
   workgang task P7 "Decide the export columns" --kind grill --body "..."
   workgang task P7 "Write the CSV exporter" --after T31 --scope "src/export/csv/**" --body "..."
   workgang task P7 "Write the Parquet exporter" --after T31 --scope "src/export/parquet/**" --model opus --body "..."
   ```

   Each command prints the new id; use it in later `--after` lists. If you have the Workgang MCP tools,
   use `create_goal`, `create_plan` and `create_task` instead: they work whether or not Workgang is
   serving. Without them, if `workgang serve` is running, use `POST /api/goals`, `/api/plans` and
   `/api/tasks` (see the `workgang-orchestrate` skill), so the running scheduler sees them at once.
   The `workgang task` command has no flag for acceptance checks: pass `acceptance` to `create_task` or
   `POST /api/tasks`, or add them afterwards with `edit_task` / `PATCH /api/tasks/<id>`.

Show the user the graph (a short list or a mermaid diagram) before you create more than a couple of
tasks, since every task you add will be run and will cost money.

## What makes a good task graph

- **Small tasks.** Each one a focused piece of work, ideally under about two hours for one session,
  with an `estimate` relative to a typical task (1).
- **Acceptance criteria in every body.** The session sees only its own spec, the context files and its
  dependencies' outcomes. Write what must be true when it's done, and the command that proves it.
- **Structured checks for every build task.** Put that command in the task's `acceptance` list as a
  `command` check (`{"id": "tests", "kind": "command", "command": "uv run pytest -q tests/export"}`);
  add `human` checks for what only a person can confirm, and `review` checks for advisory points (never
  required). A build task without a command check is accepted, with a warning. Check ids are unique in
  the task; a check's version is a hash of everything but its description, so rewording a description
  keeps a waiver while changing the command does not.
- **Decisions before building.** If something is undecided, add a `grill` task to settle it with the
  user, or a `review` task for a design document, and make the build tasks depend on it. In
  unattended mode, only `build` and `plan` tasks start, so put human tasks early.
- **Waiting on the world.** Use an `external` task for data or sign-off from outside, and make the work
  that needs it depend on it.
- **Tests first if there are none.** Merges are gated on `gate.commands`; if the project has no
  tests, the first build task sets up a harness.
- **A scope for each build task.** Globs of the paths it may change, such as `packages/api/**`.
  Tasks with disjoint scopes run in parallel without merge conflicts; overlapping ones are serialised.
  In a monorepo keep each task to one package. Leave scope out only for truly cross-cutting work.
- **Only real dependencies.** Every `depends_on` edge serialises work. Depend on a task only if you
  need its result; the graph must have no cycles (Workgang refuses them).
- **Models only when it matters.** `--model haiku` for small mechanical work, `--model opus` for hard
  design or debugging, `--effort` likewise; otherwise leave them for the configured default.
- **Priority** (`priority`, and the plan's priority) breaks ties; the scheduler already favours long
  critical paths.

## A task body template

```markdown
Add a CSV exporter for reports.

Context: the columns were decided in T31 (see its outcome). Reports live in `src/reports/`.

Acceptance criteria:
- `export_csv(report, path)` in `src/export/csv/writer.py` writes the decided columns, UTF-8, with a header.
- Tests in `tests/export/test_csv.py` cover an empty report and a report with non-ASCII text.
- `uv run pytest -q tests/export` passes.

Out of scope: Parquet (T33), the export button in the UI.
```

## Checking a plan that Workgang proposed

When a planning task's review is in the inbox, read the review document and the draft tasks
(`GET /api/tasks/<plan task>` lists them under `drafts`; their specs are under
`.workgang/plans/P*/tasks/`). Check them against the list above and give the user your findings: tasks
that are too big, missing acceptance criteria or command checks, missing or overlapping scopes, needless dependencies,
undecided questions hidden inside build tasks. The user decides; respond with their verdict, using
`{"verdict": "changes", "text": "..."}` to send your agreed feedback back to the planner.

## Changing an existing plan

- Edit a task's spec with `PATCH /api/tasks/<id>` (title, body, depends_on, scope, acceptance, model, ...), or,
  when Workgang isn't running, edit its file under `.workgang/plans/` and it's read on the next start.
- Don't edit a task that is `running` or `merging`; message its session instead.
- To drop work, reject or cancel the task (with the user's go-ahead); its dependants are flagged so
  you can re-point their dependencies.
- To re-plan a whole plan, add a new plan with a planner: `workgang plan G4 "Revised approach" --body "..."`.
