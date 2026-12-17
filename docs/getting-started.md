# Getting started

## 1. Try the demo

```powershell
workgang demo --open
```

This creates a throwaway git repo in your temp folder, adds a goal with seven sample tasks, and serves the GUI with a scripted fake runner. Nothing calls Claude and nothing costs money. You'll see:

- a **grill** task asking you three questions live in the **Inbox**,
- a **review** task that produces a design doc for you to approve, with inline comments,
- **build** tasks that edit files, hit a permission request, or stray outside their write scope,
- an **external** task waiting for data you mark as received,
- a finished task with its cost in the **Ledger**.

## 2. Set up a real project

```powershell
cd C:\code\my-project          # a git repo; keep this checkout on main
workgang init                   # creates .workgang/ and commits it
notepad .workgang\config.toml   # set your gate commands (tests/lint)
notepad .workgang\context\global.md
workgang serve --open           # http://127.0.0.1:8765
```

- `gate.commands` in `config.toml` are what every task must pass before it merges, for example `["uv run pytest -q", "uv run ruff check ."]`. See [Configuration](configuration.md).
- `context/global.md` goes into every session's briefing. Describe the project, its conventions and anything a new contributor should know.

## 3. Give it a goal

Click **New goal** and describe what you want. Workgang creates a goal, a plan and a planning task. The planner proposes tasks and asks you to review them. Once you approve, the tasks run.

While they run:

- The **Board** shows what needs you, what's running and what's next.
- The **Inbox** collects questions, reviews, permission requests and errors.
- The **Graph** shows the task dependencies and the critical path.
- Each task's page shows its live activity, its diff, its sessions and commits, and a **Take over** tab that opens the session in a real terminal (`claude --resume`).

Switch between **Attended**, **Unattended** and **Paused** in the top bar. See [Concepts](concepts.md#modes).

## Headless use

Everything the GUI does is also available from the command line:

```powershell
workgang goal "Add CSV export"                  # a goal with a planning task
workgang plan G1 "Export work" --scope "src/export/**"
workgang task P1 "Write the exporter" --kind build --after T2,T3
workgang run --mode unattended                  # run until idle, then print status
workgang status                                 # plans and tasks (--json for scripts)
workgang inbox                                  # items waiting on you
workgang respond 4 '{"verdict":"approve"}'      # answer one
workgang mode paused
```

Run `workgang --help` or `workgang <command> --help` for every option.

## From Claude Code

Install the [Claude Code skills](claude-code-skills.md) (`workgang skills install`) and you can ask a Claude Code
session in your repository to do the same: report on the board, plan new work into tasks, or walk you
through the inbox.
