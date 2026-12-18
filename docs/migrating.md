# Migrating existing work

Most repositories already keep their plans somewhere: a Task Master file, a `backlog/` folder, spec-kit
or Kiro specs, superpowers plans, Matt Pocock's `.scratch` issues, a `TODO.md`, a roadmap, GitHub issues.
`workgang migrate` brings that work into Workgang so you don't have to type it in again.

It works in two halves, so Claude is only used where judgement is needed:

1. **Local parsing.** Workgang detects the structured formats below and turns them straight into plans
   and tasks, keeping their dependencies and priorities. This takes a fraction of a second and costs
   nothing. Work that the source marks as finished is listed in the plan for context, not imported.
2. **A planning task for the prose.** Roadmaps, PRDs and free-form plans can't be parsed reliably, so each
   group of them becomes one Workgang [planning task](concepts.md). When it runs, a Claude Code session
   reads those files, skips what is already done, avoids duplicating what was imported, and proposes draft
   tasks. You approve them in the inbox before anything is built.

Migration is **additive**. Your source files are never edited, moved or deleted, and
`.workgang/migrated.json` records what was imported, so running `workgang migrate` again later only adds
new work.

## Usage

```bash
workgang migrate                       # dry run: what was found, and what --apply would create
workgang migrate --json                # the same, with every parsed task, for scripts or Claude
workgang migrate --apply               # create the plans and tasks, in one commit on main
```

| Option | Meaning |
|---|---|
| `--apply` | Create the plans and tasks. Without it nothing changes. |
| `--only spec-kit,checklist` | Only these formats (the ids in the table below). |
| `--github-issues` | Also import open GitHub issues, through the [GitHub CLI](https://cli.github.com/) (`gh`). |
| `--goal G2` | Put the new plans under an existing goal instead of a new "Migrate existing work" goal. |
| `--no-claude` | Import the structured sources only, and leave prose files for a later run (see below). |
| `--repo PATH` | The repository (default: the current folder). |

`--apply` refuses while `workgang serve` is running for the repository, because it commits on main and
must not race the server's merges. Stop the server, migrate, and start it again.

### Without Claude

Only the prose step needs an agent. With `--no-claude`, or when Workgang can tell that no session could
start (for example `ANTHROPIC_API_KEY` isn't set in `api_key` mode, the Claude Agent SDK is missing, or
the CLI of a non-Claude default agent isn't installed), migration still imports every structured source.
Prose files are listed as skipped with the reason, and no planning task is created for them. They are
not recorded in `.workgang/migrated.json`, so once Claude Code (or another agent) is set up, running
`workgang migrate --apply` again hands them off. Workgang can't check a claude.ai subscription login
without starting a session, so in `subscription` mode use `--no-claude` if you aren't signed in.

Then check the result with `workgang status` or in the GUI, and tidy what parsing can't know: give build
tasks a [write scope](write-scopes.md) so they can run in parallel, merge near-duplicates, and turn open
questions into `grill` tasks.

From Claude Code, the `workgang-migrate` [skill](claude-code-plugin.md) walks through the same steps with
you, and the plugin's MCP server has matching `migrate_inventory` and `migrate_apply` tools.

## Supported formats

| Id | Tool | Where it looks | How it maps |
|---|---|---|---|
| `task-master` | [Task Master](https://github.com/eyaltoledano/claude-task-master) | `.taskmaster/tasks/tasks.json`, or a legacy `tasks/tasks.json` | One plan per tag. Tasks keep `dependencies` and `priority`; details, test strategy and subtasks go into the task body. `done` and `cancelled` are skipped. |
| `backlog-md` | [Backlog.md](https://github.com/MrLesk/Backlog.md) | `backlog/tasks/*.md`, `.backlog/`, or `backlog_directory` from `backlog.config.yml` | Front matter `status`, `dependencies`, `priority`, `labels`. Drafts and completed tasks are left out. |
| `spec-kit` | [spec-kit](https://github.com/github/spec-kit) | `specs/<feature>/tasks.md` | One task per phase, carrying its checklist (spec-kit's items are a few minutes each). Setup and foundational phases block what follows, user-story phases run in parallel, and a later polish phase waits for the stories. |
| `kiro` | [Kiro](https://kiro.dev/docs/specs/) | `.kiro/specs/<feature>/tasks.md` | Top-level checkboxes become tasks, in order; sub-items go into the body. |
| `superpowers` | [superpowers](https://github.com/obra/superpowers) | `docs/superpowers/plans/*.md`, `docs/plans/*.md` | Each `### Task N:` section becomes a task, in order. A plan without such sections goes to the planning task. |
| `scratch` | [Matt Pocock's skills](https://github.com/mattpocock/skills), local tracker | `.scratch/<feature>/issues/NN-*.md` | `Status:`, `Type:` and `Blocked by: NN, NN` lines. `ready-for-human` becomes an external task and `needs-info` a grill. Features with only a `spec.md` or `map.md` go to the planning task. If `docs/agents/issue-tracker.md` says GitHub, use `--github-issues`. |
| `ccpm` | [CCPM](https://github.com/automazeio/ccpm) | `.claude/epics/<epic>/epic.md` and `NNN.md` | One plan per epic. `depends_on` is kept and `conflicts_with` noted. PRDs without an epic go to the planning task. |
| `bmad` | [BMAD Method](https://github.com/bmad-code-org/BMAD-METHOD) | `docs/stories/*.md` | Stories in order within each epic; a `## Status` of Done is skipped. |
| `claude-plans` | Claude Code plan files | `.claude/plans/*.md` | Plans with a `todos` list in front matter are parsed; plan-mode prose goes to the planning task. |
| `checklist` | Plain Markdown | `TODO.md`, `TASKS.md`, `BACKLOG.md`, `tasks/todo.md`, `docs/TODO.md` ... | Top-level `- [ ]` items, grouped into plans by heading. Ticked items and anything under a "Done" heading are skipped. A TODO.md of `##` sections without checkboxes becomes one task per section. |
| `prose` | Anything else | `ROADMAP.md`, `PLAN.md`, `PRD.md`, `SPEC.md`, `IDEAS.md`, `NEXT.md` (also under `docs/`) | A planning task reads them. |
| `github` | GitHub issues | with `--github-issues` | Open issues. "Blocked by #N" and "Depends on #N" become dependencies; `wontfix`, `duplicate` and `invalid` are skipped. |

Something else? `workgang goal "Migrate our Jira export" --body "Read exports/jira.csv and ..."` creates
a planning task that does the same job as the prose step.

## What gets created

- One goal, **Migrate existing work** (or the goal you name with `--goal`), whose description lists the
  sources.
- One plan per source plan (a Task Master tag, a spec, an epic, a checklist heading ...). Its description
  says where it came from and lists what the source already marked as done.
- Tasks in `blocked` or `ready` status, like tasks you add yourself, so a running `workgang serve` can
  start them. Each body ends with the file (and line) it came from. A dependency that can't be matched,
  for example on a task that doesn't exist, is dropped and named in the body.
- A `Plan: migrate ...` planning task for each group of prose files.

Imported build tasks run like any other: run `workgang serve` in attended mode first if you want to
watch them, and set [caps](ledger-and-caps.md) before going unattended.
