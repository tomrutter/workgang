---
name: workgang-migrate
description: Move a repository's existing plans and tasks into Workgang - Task Master, Backlog.md, spec-kit, Kiro specs, superpowers plans, Matt Pocock skills .scratch issues, CCPM epics, BMAD stories, TODO.md checklists, roadmaps and PRDs, or GitHub issues - using `workgang migrate` for the structured parts and a Workgang planning task for the prose. Use when the user wants to start using Workgang in a repo that already tracks work some other way.
---

# Migrating existing work into Workgang

`workgang migrate` does the mechanical part in local Python: it detects the formats below, parses them
into plans and tasks with their dependencies, and leaves prose to a Workgang planning task, which a
Claude Code session runs later and whose draft tasks the user approves. It is additive: source files
are never changed, and `.workgang/migrated.json` remembers what was imported, so running it again only
adds what is new. Read the `workgang-model` skill first if you don't know Workgang's goals, plans and
tasks.

## Steps

1. **Look before importing.** Run the dry run and read the report with the user:

   ```bash
   workgang migrate                 # what was found, and what --apply would create
   workgang migrate --json          # the same, machine-readable, with every parsed task
   ```

   With the Workgang MCP tools, `migrate_inventory` gives the same answer. Use `--json` when you need
   detail; it saves reading the source files yourself. Each source has a
   `format`, `paths`, parsed `plans` with `tasks` (`done` ones are skipped on import), and `fuzzy: true`
   for prose that a planning task will read.
2. **Narrow it if needed.** `--only spec-kit,checklist` limits the formats. Add `--github-issues` to
   bring in open GitHub issues through `gh` (it is opt-in because it uses the network). If a source is
   stale (an old TODO.md, a superseded roadmap), leave it out with `--only` rather than importing noise.
3. **Apply, with the user's go-ahead**, since every imported build task will be run and cost money:

   ```bash
   workgang migrate --apply                 # under a new goal, "Migrate existing work"
   workgang migrate --apply --goal G2       # or under an existing goal
   ```

   (`migrate_apply` with the MCP tools.) This commits the new spec files on main in one commit. It
   refuses while `workgang serve` is running, so its commit can't race a merge: ask the user to stop
   the server first and start it again afterwards.
4. **Check the result** with `workgang status`. Fix what parsing can't know: merge near-duplicates,
   add write scopes (`scope`) so tasks run in parallel safely, and set kinds (a task that is really a
   decision should be a `grill`). Edit through the CLI or API (see `workgang-plan` and
   `workgang-orchestrate`), not by moving the source files.
5. **Prose sources** each get a `Plan: migrate ...` planning task. Its session reads the listed files,
   skips work that is already done, avoids duplicating the imported tasks, and proposes drafts for the
   user to approve in the inbox. Nothing is built from prose until the user approves.
   If the user has no Claude login or API key for Workgang's sessions (or wants only the structured
   parts), use `--no-claude` (`no_claude` with the MCP tools): prose is listed as skipped and left for a
   later run. Workgang also skips it by itself when it can tell no session could start, and says why.

## What it understands

| Format | Where | How it maps |
|---|---|---|
| Task Master | `.taskmaster/tasks/tasks.json` (or legacy `tasks/tasks.json`) | one plan per tag; tasks keep `dependencies` and `priority`; subtasks become a checklist in the task |
| Backlog.md | `backlog/tasks/*.md` (or `backlog_directory` in `backlog.config.yml`) | front matter `status`, `dependencies`, `priority`; drafts are left out |
| spec-kit | `specs/<feature>/tasks.md` | one task per phase; setup and foundational phases block the stories, stories run in parallel, polish waits for them |
| Kiro | `.kiro/specs/<feature>/tasks.md` | top-level checkboxes in order; sub-items go into the task body |
| superpowers | `docs/superpowers/plans/*.md`, `docs/plans/*.md` | each `### Task N:` section in order; plans without them go to the planning task |
| Matt Pocock skills | `.scratch/<feature>/issues/NN-*.md` | `Status:`, `Type:` and `Blocked by:` lines; `ready-for-human` becomes an external task, `needs-info` a grill |
| CCPM | `.claude/epics/<epic>/NNN.md` | one plan per epic; `depends_on`, `conflicts_with` kept |
| BMAD | `docs/stories/*.md` | stories in order per epic; `## Status` Done is skipped |
| Claude plan files | `.claude/plans/*.md` | a `todos` list in front matter is parsed; plan-mode prose goes to the planning task |
| Checklists | `TODO.md`, `TASKS.md`, `BACKLOG.md`, `tasks/todo.md` ... | `- [ ]` items, grouped by heading; ticked items and a "Done" section are skipped |
| Prose | `ROADMAP.md`, `PLAN.md`, `PRD.md`, `SPEC.md`, `.claude/prds/*.md` ... | a planning task reads them |
| GitHub issues | with `--github-issues` | open issues; "Blocked by #N" becomes a dependency; `wontfix` and `duplicate` are skipped |

For a format not listed, run `workgang goal "Migrate <tool> tasks" --body "Read <paths> and ..."`: the
planning task it creates does the same job as a migration's prose step.
