# Claude Code skills

Workgang ships four [Claude Code skills](https://code.claude.com/docs/en/skills) that teach an ordinary
Claude Code session how a Workgang project works. With them installed, you can open Claude Code in your
repository and ask things like "what's waiting on me?", "plan the CSV export as Workgang tasks" or
"why did T12 fail?", and the session knows where to look and how to act through Workgang rather than
around it.

| Skill | What it teaches |
|---|---|
| `workgang-model` | Goals, plans and tasks; task kinds and statuses, with the legal transitions; the dependency graph; write scopes; the inbox; notes; the ledger and caps; where everything lives under `.workgang/` |
| `workgang-plan` | Turning what you want into a good task graph (small tasks, acceptance criteria, scopes, decisions before building), creating it with the CLI or API, and checking a plan that Workgang's own planner proposed |
| `workgang-migrate` | Moving a repository's existing plans and tasks (Task Master, Backlog.md, spec-kit, TODO.md, roadmaps ...) into Workgang with `workgang migrate`; see [Migrating existing work](migrating.md) |
| `workgang-orchestrate` | Reading the board, routing inbox items, task actions (retry, message, reopen, ...), modes, caps and rollback, through the CLI or the HTTP API of a running `workgang serve`, with a full API reference |

The skills are additive: they change nothing about how Workgang runs. Claude loads one when your request
matches it, or you can call one by name, such as `/workgang-orchestrate`.

## Install

Pick one of these.

=== "As a plugin"

    The repository is also a Claude Code plugin marketplace. In Claude Code:

    ```text
    /plugin marketplace add tomrutter/workgang
    /plugin install workgang@workgang
    ```

    On Claude Code 2.1.275 or later, `/plugin install workgang --marketplace tomrutter/workgang` does both
    in one step. From your shell: `claude plugin marketplace add tomrutter/workgang`, then
    `claude plugin install workgang@workgang`. Plugin skills are namespaced, so you call them as
    `/workgang:workgang-orchestrate` and so on. `/plugin` updates them later.

=== "With the workgang command"

    The skills are also inside the `workgang` package, so they always match the version you run:

    ```bash
    workgang skills install            # into ~/.claude/skills, for every project
    workgang skills install --project  # into ./.claude/skills, to commit and share with collaborators
    ```

    Run it again after upgrading Workgang. A skill folder you have edited is left alone unless you add
    `--force`. `workgang skills list` names the skills, and `workgang skills path` prints the plugin
    folder, which you can also load for one session with `claude --plugin-dir "$(workgang skills path)"`.

## Skills and Workgang's own sessions

The sessions Workgang runs for its tasks load project settings, so they also see skills installed with
`--project`. They don't need them: each one is briefed with its task and talks to Workgang through its own
tools (`complete_task`, `ask_user`, `propose_tasks`, ...). The skills recognise that situation and tell
such a session to follow its briefing. Skills installed in `~/.claude/skills` or as a plugin aren't loaded
by task sessions at all, which is why that is the default.

## What the skills tell Claude to respect

- Workgang owns the state. Claude reads it and asks Workgang to change it, through the CLI when Workgang
  isn't running and through the HTTP API when `workgang serve` is, because that process holds the live
  sessions. It doesn't edit `.workgang/state.db`, move statuses, or touch `workgang/*` branches,
  worktrees or rollback tags.
- The inbox is yours. Claude shows you questions, reviews and permission requests and responds with your
  answer; it doesn't approve or grant on its own judgment.
- Spending and destructive steps need your say-so: starting `workgang serve` or `workgang run`, raising
  caps or concurrency, rejecting or reopening tasks, and rolling back merges.
