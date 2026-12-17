# Claude Code plugin

Workgang comes with a Claude Code plugin that lets an ordinary Claude Code session work with a Workgang
project. Open Claude Code in your repository and ask things like "what's waiting on me?", "plan the CSV
export as Workgang tasks" or "why did T12 fail?", and the session knows where to look and acts through
Workgang rather than around it.

The plugin is extra to the `workgang` package and changes nothing about how Workgang runs. It has two
parts:

- **Three [skills](https://code.claude.com/docs/en/skills)** that teach Claude the data model, planning and
  orchestration.
- **An MCP server**, `workgang mcp`, whose tools read and change the project: the board, tasks, the inbox,
  notes, creating goals, plans and tasks, responding to inbox items and task actions.

| Skill | What it teaches |
|---|---|
| `workgang-model` | Goals, plans and tasks; task kinds and statuses, with the legal transitions; the dependency graph; write scopes; the inbox; notes; the ledger and caps; where everything lives under `.workgang/` |
| `workgang-plan` | Turning what you want into a good task graph (small tasks, acceptance criteria, scopes, decisions before building), creating it, and checking a plan that Workgang's own planner proposed |
| `workgang-migrate` | Moving a repository's existing plans and tasks (Task Master, Backlog.md, spec-kit, TODO.md, roadmaps ...) into Workgang with `workgang migrate`; see [Migrating existing work](migrating.md) |
| `workgang-orchestrate` | Reading the board, routing inbox items, task actions (retry, message, reopen, ...), modes, caps and rollback, through the MCP tools, the CLI or the HTTP API, with a full API reference |

| MCP tool | Does |
|---|---|
| `status` | Overview: mode, running tasks, inbox count, task counts, spend and caps, what needs you, what's next |
| `list_tasks`, `get_task` | Tasks filtered by status, plan or kind; one task in full with its recent events |
| `inbox`, `notes` | What waits on you; notes sessions shared |
| `respond` | Answers an inbox item with your decision |
| `create_goal`, `create_plan`, `create_task`, `edit_task` | Plan work |
| `task_action` | Message, retry, restart, resolve, widen, reopen, reject or cancel a task |
| `set_mode`, `init_project` | Attended, unattended or paused; set up Workgang in a repo |
| `migrate_inventory`, `migrate_apply` | Find a repo's existing plans and tasks, then import them ([Migrating existing work](migrating.md)) |

Each tool call goes to the running `workgang serve` over its HTTP API when there is one, since that process
holds the live sessions, and otherwise opens the project directly, like the CLI. So the tools work whether
or not Workgang is running.

## Install

=== "As a plugin"

    The repository is a Claude Code plugin marketplace. In Claude Code:

    ```text
    /plugin marketplace add tomrutter/workgang
    /plugin install workgang@workgang
    ```

    On Claude Code 2.1.275 or later, `/plugin install workgang --marketplace tomrutter/workgang` does both
    in one step. From your shell: `claude plugin marketplace add tomrutter/workgang`, then
    `claude plugin install workgang@workgang`. `/plugin` updates it later.

    The plugin starts its MCP server with [uv](https://docs.astral.sh/uv/), as
    `uvx --from workgang==<version> workgang mcp`, so it brings the matching Workgang with it: with uv on
    your PATH you don't need to install Workgang first. Plugin skills are namespaced, so you call them as
    `/workgang:workgang-orchestrate` and so on.

    The MCP server arrives in the first release after 0.1.0; until then the plugin's skills work and its
    MCP server doesn't start.

=== "From the workgang package"

    If you installed Workgang already, its package carries the same skills and server:

    ```bash
    workgang skills install                          # skills into ~/.claude/skills
    claude mcp add --scope user workgang -- workgang mcp   # the MCP server, for every project
    ```

    Run `workgang skills install` again after upgrading Workgang. A skill folder you have edited is left
    alone unless you add `--force`; `--project` installs into `./.claude/skills` instead, to commit and
    share. `workgang skills list` names the skills, and `workgang skills path` prints the plugin folder,
    which you can load for one session with `claude --plugin-dir "$(workgang skills path)"`.

    `workgang mcp` finds the project from its working directory (the nearest folder with a `.workgang/`
    folder), or from `--repo`.

## Workgang's own sessions

The sessions Workgang runs for its tasks load project settings, but not user settings or plugins. They
don't need any of this: each one is briefed with its task and talks to Workgang through its own built-in
tools (`complete_task`, `ask_user`, `propose_tasks`, ...).

- Install the plugin, or the skills and the MCP server, at **user** scope, as above. Don't register
  `workgang mcp` in a committed project `.mcp.json`, where task sessions would load it too.
- Skills installed with `--project` are visible to task sessions. They recognise that situation and tell
  such a session to follow its briefing.

## What the plugin tells Claude to respect

- Workgang owns the state. Claude reads it and asks Workgang to change it. It doesn't edit
  `.workgang/state.db`, move statuses, or touch `workgang/*` branches, worktrees or rollback tags.
- The inbox is yours. Claude shows you questions, reviews and permission requests and responds with your
  answer; it doesn't approve or grant on its own judgment.
- Spending and destructive steps need your say-so: starting `workgang serve` or `workgang run`, changing the
  mode, raising caps or concurrency, rejecting, cancelling or reopening tasks, and rolling back merges.
