# Changelog

All notable changes to Workgang are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and Workgang uses [Semantic Versioning](https://semver.org/). While the version is 0.x, minor releases may change the `.workgang/` file formats; any such change is called out here.

## [Unreleased]

### Added

- Structured acceptance checks. A task's front matter can list `acceptance:` checks, each with an `id`, `kind` (`command`, `human`, or advisory `review`), `command`, `description` and `required`. They round-trip through task files, `POST`/`PATCH /api/tasks`, the MCP `create_task`/`edit_task` tools and planner proposals. Invalid checks are refused with a message naming the check; a build task without a command check is accepted with a warning (`acceptance_warnings`). Running the checks in the merge gate comes later. See [Concepts](https://tomrutter.github.io/workgang/concepts/#acceptance-checks).
- The merge gate runs each `command` acceptance check on the rebased candidate and stores the result as evidence bound to the commit it tested: check id and version, command, start and finish times, exit status, the last 20 KB of output (the full log, up to 1 MB, goes to the gitignored `.workgang/evidence/`), session, merge operation and whether the check is required. Evidence rows are immutable, become stale when the branch gets a new commit or the check changes, and are recorded as `evidence` events. `state.db` moves to `user_version` 5 (an `evidence` table), upgraded automatically. See [Concepts](https://tomrutter.github.io/workgang/concepts/#acceptance-checks).
- The merge gate requires evidence before it lands a task with acceptance checks. A required `command` check that fails on the candidate sends the task back for a fix, as a failed gate command does. A required `human` check becomes an inbox item (type `check`), and the merge waits in the new `AWAITING_CHECKS` state until a person passes, fails or waives it. The wait survives a restart. Only a person can waive a check, and the reason is mandatory: from the inbox, `POST /api/tasks/<id>/checks/<check>/waive` or `workgang waive`. Each waiver is recorded as immutable evidence bound to the check's version, in `decisions.md` and as a `waiver` event. Agents can't waive through MCP. Tasks without checks merge as before. See [Concepts](https://tomrutter.github.io/workgang/concepts/#evidence-before-merge-human-checks-and-waivers).
- A task timeline built from the event log: a **Timeline** tab on the task page, `GET /api/tasks/<id>/timeline` and `workgang events [--task T] [--all] [--limit N]`. `workgang events --json` and `?export=1` export the events as JSON with secrets and prompt bodies redacted (`--include-prompts` / `include_prompts=1` keeps prompt bodies). See [Concepts](https://tomrutter.github.io/workgang/concepts/#timeline-and-event-export).

### Changed

- **`.workgang/` schema 2.** Task files may now carry `acceptance:`, so Workgang writes `schema: 2` (and `schema = 2` in `config.toml`). Run `workgang upgrade` on a 0.2.0 project; only the schema markers change. Workgang 0.2.0 refuses schema 2 files rather than dropping the checks. `state.db` moves to `user_version` 3 (a new `acceptance` column), upgraded automatically when it opens.

- Every task status change is recorded as a structured event in the same database transaction as the change: previous and new status, who caused it (`user`, `scheduler`, `agent`, `backend`, `git`, `ci` or `system`) and a one-line reason, plus the plan, goal and session. Events are append-only; the database refuses to change or delete them.
- `.workgang/state.db` now has its own version (`user_version` 2), separate from the `.workgang/` file schema. Workgang upgrades an older database in place when it opens it, after backing it up to `.git/workgang-backups/`. Older Workgang releases cannot open an upgraded database. See [Compatibility and upgrades](https://tomrutter.github.io/workgang/compatibility/#the-statedb-version).
- The merge gate lands exactly the commit it validated, with a compare-and-swap on `refs/heads/main` (`git update-ref` with the expected old value) instead of `git merge --ff-only <branch>`, which landed whatever the branch pointed at by then. If main moves while the gate runs (or a commit lands on the task branch), nothing lands: Workgang records why (a `merge_op` event with code `main_moved` or `branch_moved`) and rebases and re-runs the gate against the new main, without using a fix attempt. After 5 re-validations in a row it stops and asks you in the inbox. The primary checkout is brought forward with `git read-tree -m -u`, so uncommitted edits to other files are kept; if you have uncommitted edits to a file the task changes, nothing lands and the inbox asks you to commit or stash them (before, the fast-forward refused and the task went to error).
- Each merge is now a recorded operation (`M<n>`, table `merge_ops` in `state.db`, `user_version` 4). Before each git step Workgang writes what it is about to do and the SHAs it expects, and afterwards what it observed (rebased, validated and landed SHAs, rollback tag, pushed commit, pull request). Each step is a `merge_step` event carrying the operation id. Failures are classed as retryable, conflict, checks, policy or fatal. A retryable failure, such as a git lock file, a timeout or a network error, is retried after 30 s, 2 min and 10 min without using a fix attempt, then goes to error with an inbox item. The merge gate's code moved to `src/workgang/merge.py`.
- On restart, Workgang reconciles each merge that was in flight with what the repository holds, instead of sending the task back to `ready`. A merge that had already landed on main is recorded and the task finished once, with no duplicate commit. A rebase left half-done is aborted and redone. A merge stopped after its gate passed lands without re-running the gate if main and the branch have not moved, and is re-validated if they have. Pull-request merges carry on from the push, the pull request or the update of main. Each decision is recorded as a `reconcile` event. A task left `merging` by 0.2 whose branch is already on main is finished too.
- Cancelling a task in the merge gate now works (`merging` → `cancelled`). It takes effect at the next step boundary, up to the compare-and-swap. After that the landing stands, and the cancel is refused as too late. Taking over a merging task likewise stops the merge before it lands.
- With `git.land = "pr"`, Workgang pushes the validated commit with an explicit lease (the SHA it last pushed, or what the remote had), so a push by someone else to the task's branch is no longer overwritten: the task goes to error and the inbox says so. Updating local main after a pull request merges is a compare-and-swap too, and keeps your uncommitted edits.

### Security

- Secrets are redacted from events when they are written (best effort) and again on export: values of secret-looking environment variables and of `[redact] env` names, secret config values, known key and token formats, `Authorization` headers, URL passwords and `token=` query values become `[redacted:<kind>]`. Commit SHAs and file paths are kept.
- The web server refuses requests a web page in your browser could forge. Without a token, any page could send state-changing requests to `127.0.0.1:8765`: the server parsed bodies as JSON whatever their content type, so a `text/plain` POST, which needs no CORS preflight, went through. Now every request other than `GET`/`HEAD`/`OPTIONS`, and every WebSocket connection, is refused with a 403 when its `Origin` is another site, and requests with a body must send `Content-Type: application/json`. The `Host` header must be `localhost`, an IP address, the bind host or a name in the new `server.allowed_hosts`, which blocks DNS rebinding. **If you reach Workgang by a host name (for example a Tailscale MagicDNS name), add it to `server.allowed_hosts`.** See [Configuration](https://tomrutter.github.io/workgang/configuration/#the-web-server).
- `GET /api/settings` no longer returns secrets: `server.token`, webhook URLs, keys, the values of agent `env` tables and passwords in URLs come back as `***`, and a new `token_set` says whether a token is set. `PUT /api/settings` never writes config, so the redacted values can't replace the real ones.
- The docs browser (`GET /api/docs/file`) and review documents (`GET /api/tasks/<id>/review`) compared paths as strings, so a sibling directory whose name starts with the repository's (`/repo-other/...`) was readable. They now check that the resolved path is inside the repository or worktree.
- Claude sessions check every tool call against Workgang's allowlist in a `PreToolUse` hook. Before, the check ran only in `can_use_tool`, which Claude Code skips for calls that a `permissions.allow` rule in the repository's `.claude/settings.json` already allows (Workgang loads project settings so that `CLAUDE.md` and project skills work). A repository, or a session writing that file in its worktree, could approve tools such as `Bash(*)` behind the allowlist's back. The handoff summary run now refuses tools the same way.

## [0.2.0] - 2026-12-17

Workgang 0.2.0 makes runs easier to trust and easier to start. The scheduler explains every task that isn't running and the inbox puts the decisions holding up the most work first. A Claude Code plugin gives any Claude Code session skills and MCP tools for driving a project, and `workgang migrate` brings in the plans and tasks a repository already keeps.

**Highlights**

- Every waiting task says why: which dependency it's blocked by, a scope overlap, the concurrency limit, a decision of yours, a cap or the mode. The scheduler starts exactly the tasks those reasons say it will. Ranking now also weighs how much work a task unblocks, plus optional deadlines.
- The inbox lists items by the work they hold up, flags urgent ones, and lets you link related questions and answer them in one go, optionally saving the answer as standing guidance.
- The `.workgang/` file formats are versioned, and `workgang upgrade` migrates 0.1.0 projects with a backup and a dry run. 0.2.0 still reads 0.1.0 files and warns until you upgrade.
- Install the Claude Code plugin with `/plugin marketplace add tomrutter/workgang`, then `/plugin install workgang@workgang`. Claude can then read the board, answer the inbox with you, plan work and act on tasks. The plugin starts Workgang with `uvx`, so it doubles as an install path.
- `workgang migrate` finds existing work in Task Master, Backlog.md, spec-kit, Kiro, superpowers, Matt Pocock's skills, CCPM, BMAD, TODO.md checklists, roadmaps and GitHub issues, and shows you what it found before importing anything.
- New [Production readiness](https://tomrutter.github.io/workgang/production-readiness/) and [Compatibility and upgrades](https://tomrutter.github.io/workgang/compatibility/) pages say plainly what is done and what is still planned.

### Added

- Versioned `.workgang/` file formats. Goal, plan and task files now record `schema: 1` in their front matter, and `config.toml` a top-level `schema = 1`; files without it are schema 0 (Workgang 0.1.0) and are still read. Starting Workgang on files from a newer Workgang refuses with a clear message; older files print a warning. See [Compatibility and upgrades](https://tomrutter.github.io/workgang/compatibility/).
- `workgang upgrade [--dry-run]`: migrates older `.workgang/` files to the current schema. It shows exactly which files change and how, backs up `.workgang/` (with `state.db`) into `.git/workgang-backups/`, validates the result, restores the backup if anything fails, and commits the upgraded files on main in one commit.
- A Claude Code plugin for working with a Workgang project from an ordinary Claude Code session. Its skills teach the data model (`workgang-model`), planning a task graph (`workgang-plan`) and driving a project (`workgang-orchestrate`); its MCP server gives Claude tools for the board, tasks, the inbox and planning. Install it from this repository's marketplace (`/plugin marketplace add tomrutter/workgang`); it starts the server with `uvx`, so it can also serve as a way to get Workgang. See [Claude Code plugin](https://tomrutter.github.io/workgang/claude-code-plugin/).
- `workgang mcp`: the stdio MCP server, usable without the plugin (`claude mcp add --scope user workgang -- workgang mcp`). It talks to a running `workgang serve` over HTTP when there is one, and to the project directly otherwise.
- `workgang skills install|list|path`: copy the plugin's skills into `~/.claude/skills` (or a project's `.claude/skills`).
- Every task that is not running now says why: blocked by named dependencies, write scope overlaps a running task, concurrency limit, waiting for your decision, the mode does not start this kind of task, a cap or budget reached, paused, and so on. Each reason has a stable rule name (`blocked_by`, `scope_overlap`, `concurrency_limit`, `needs_human`, `mode_kind`, `cap_reached`, ...), a sentence, and the tasks or inbox items it waits on. It appears as `schedule_reason` in `GET /api/state` and `GET /api/tasks/<id>`, under each task in `workgang status`, and on the board and task page. The scheduler starts exactly the tasks these reasons mark `starting`, so the explanation and the behaviour cannot drift apart.
- Smarter scheduling. Among tasks of equal priority and critical path, the one that more unfinished work waits on starts first. Tasks can have an optional `deadline` (ISO date or date-time) in their front matter; overdue tasks rank first within a priority. `limits.reserve_for_unblockers` keeps a slot for short tasks that unblock others. When tasks compete for slots, their scheduling reason names the ranking rule that decided (`ranked_by`), and a task held back by the reserve shows the new `reserved_slot` reason. The `deadline` field is part of schema 1, so no migration is needed. See [Concepts](https://tomrutter.github.io/workgang/concepts/#modes).
- Inbox triage. Each open inbox item shows the tasks it blocks and the work held up behind them (tasks and total estimate), and the inbox lists the items holding up the most work first. Related or duplicate items can be linked by hand (suggestions are shown, nothing is linked or answered automatically); links are kept after an item is answered. An item that at least `notify.urgent_downstream` tasks (default 3) wait behind is marked urgent and escalated with one extra notification, once, also across restarts and across linked items. `GET /api/inbox` adds `triage` and `links`; new `POST /api/inbox/link` and `POST /api/inbox/<id>/unlink`. See [Messages, notes and notifications](https://tomrutter.github.io/workgang/messages-and-notes/#inbox-triage).
- Answer once, apply to selected linked questions: under a question linked with others, tick the linked questions that should get the same answer; the inbox lists the affected tasks and asks for confirmation first. Each one gets its own decision-log entry; unticked items stay open, and only questions propagate (never reviews, permissions or other consequential items). An answer can also be saved as standing guidance in `.workgang/context/standing.md`. `POST /api/inbox/<id>/respond` accepts `apply_to` and `standing`. See [Messages, notes and notifications](https://tomrutter.github.io/workgang/messages-and-notes/#inbox-triage).
- `workgang migrate` brings a repository's existing plans and tasks into Workgang. Local parsing handles Task Master, Backlog.md, spec-kit, Kiro specs, superpowers plans, Matt Pocock's `.scratch` issues, CCPM epics, BMAD stories, `.claude/plans` todo lists, TODO-style checklists and, with `--github-issues`, open GitHub issues, keeping their dependencies. Roadmaps, PRDs and other prose become a planning task whose Claude Code session proposes draft tasks for you to approve. It is a dry run unless you pass `--apply`, never changes the source files, and records what it imported in `.workgang/migrated.json` so later runs only add new work. A new `workgang-migrate` skill walks a Claude Code session through it. See [Migrating existing work](https://tomrutter.github.io/workgang/migrating/).

### Changed

- The README, the documentation home page and the PyPI description now lead with what Workgang guarantees today (persistent plans, scoped execution, human decisions in one inbox, a merge gate in front of main) instead of running sessions in parallel, and list what is still on the roadmap (evidence-based acceptance checks, integration validation, crash-safe merges, security profiles), linking to [Production readiness](https://tomrutter.github.io/workgang/production-readiness/).
- A new [Production readiness](https://tomrutter.github.io/workgang/production-readiness/) page gives the status of crash recovery, git idempotency, database migration and backup, worktree cleanup, secret handling, sandboxing, network restrictions, rate limits, CI and pull-request recovery, platforms, upgrade compatibility, and data export and deletion: not started, partial or done, with the tests and docs behind each and the planned task that will change it.
- The documentation now says plainly that write scopes are change governance, not a sandbox: they check the branch's diff at the merge gate and send out-of-scope Edit-tool writes to the inbox, but don't stop reads, network calls, writes outside the worktree through shell commands, or other side effects. `SECURITY.md` has a new threat-model section. See [Write scopes](https://tomrutter.github.io/workgang/write-scopes/#what-a-write-scope-doesnt-do).

### Fixed

- After a restart, an update to an open inbox item no longer sends its notification a second time.
- `workgang run` (and `Engine.wait_idle`) no longer returns while a task whose session has ended is still being reviewed or merged, which could leave tasks stuck in `merging`.
- `workgang doctor` exits with status 1 when a check fails, instead of crashing on a missing import.

## [0.1.0] - 2026-12-17

The first public release of Workgang: run a crew of Claude Code sessions on one repository, each in its own git worktree, with a merge gate that keeps main green and an inbox that brings you only the decisions that need you.

**Highlights**

- Plan a goal into a task graph, approve it, and let the scheduler run tasks in parallel by priority and critical path.
- Every task merges through a gate that rebases, runs your checks and tags a rollback point before main moves.
- Questions, reviews, permission requests and budget stops land in one inbox. You can take over any session in a browser terminal.
- Per-task model and effort with automatic escalation, a cost ledger with caps and budgets, write scopes for monorepos, and optional pull-request landing.
- Built for native Windows (no WSL needed), and works on macOS and Linux too.

**Install**

```bash
uv tool install workgang     # or: pipx install workgang
workgang demo                # a token-free tour of the GUI
```

Read the [documentation](https://tomrutter.github.io/workgang/) to get started. Workgang is 0.x, so file formats under `.workgang/` may still change between minor releases. Any such change will be called out here.

### Added
- **Planning and tasks:** goals, plans and a task DAG with five kinds (`plan`, `build`, `grill`, `review`, `external`); planner sessions propose tasks for your approval; task specs are markdown committed under `.workgang/`.
- **Scheduler:** attended, unattended and paused modes; priority by plan, task and critical-path length; live-adjustable concurrency; task timeout and stall watchdog; crash-safe resume of running sessions.
- **Isolation and merging:** one git worktree and branch per task; a merge gate that rebases, runs your checks, tags a `workgang/pre-<task>` rollback point and fast-forwards main; automatic fix attempts on conflicts or failing checks; rollback from the GUI.
- **Human in the loop:** an inbox for questions, reviews, permission requests, budget stops and errors; a graphical question deck for `AskUserQuestion` and `ask_user` with live answers; review documents with inline comments; take-over of any session in a browser terminal (ConPTY on Windows).
- **Lean sessions:** scoped briefings with a decision log and standing decisions; handoff to a fresh session after repeated fixes or a large context.
- **Write scopes** for monorepos, enforced in the briefing, at edit time and at the merge gate, with per-package `[[gate.scoped]]` checks.
- **Ledger and caps:** per-session cost ledger, commit ledger, cost by area, resettable per-mode caps, and per-session, per-task and daily budgets passed to Claude Code as `max_budget_usd`.
- **Authentication modes:** API key (default), personal claude.ai subscription, any Anthropic-compatible endpoint, or a local model server.
- **Web GUI:** board, inbox, task graph, task pages, ledger, repo docs browser and settings.
- **CLI:** `init`, `serve`, `goal`, `plan`, `task`, `status`, `inbox`, `respond`, `mode`, `run` and a token-free `demo`.
- **Project:** documentation in `docs/`, published as a website with Zensical and GitHub Pages, a contributing guide, code of conduct, security policy, issue and pull request templates, third-party notices, and a release workflow that attaches the wheel to each GitHub release.
- **Install from PyPI:** `uv tool install workgang`, `pipx install workgang` or `pip install workgang`. The package includes the built web UI. Each release is uploaded by the release workflow using trusted publishing.
- **Tooling:** `scripts/build_frontend.py` for installing and upgrading the UI; a pinned `claude-agent-sdk` with a contract test and a weekly canary against the newest SDK; CI on Windows and Linux.
- **Model and effort per task** (`model:`, `effort:` in the front matter, the task page, `--model` / `--effort`), defaults per task kind in `[models]`, and **tier escalation**: once a fix attempt has failed, the next attempt runs one step up `models.tiers` (haiku → sonnet → opus by default).
- **Notifications** for new inbox items and pull-request events: a webhook (`json`, `slack`, `discord` or `ntfy`), desktop notifications on Windows, macOS and Linux, and optional browser notifications from the GUI.
- **Messages to running sessions:** a message on a running task reaches its session at its next tool call without stopping it; the board can message every running session at once.
- **Shared notes:** a `share_note` tool lets sessions tell each other about interfaces, warnings, conventions, decisions and discoveries; notes reach running sessions in the plan and later briefings.
- **Reviewer step:** with `gate.reviewer = true`, a read-only reviewer session approves a finished task or sends it back with comments before the merge gate runs.
- **Pull-request landing:** with `git.land = "pr"`, tasks that pass the gate are pushed and opened as pull requests through `gh`; failing CI (with GitHub Actions logs) and review comments go back to the task's session, and the task finishes when the PR merges. New status `pr_open`.
- **Other agent CLIs:** `[agents.<name>]` profiles with `type = "cli"` run a task on Codex, Gemini CLI, Copilot CLI or `claude -p`, reporting back through `WORKGANG-RESULT:` lines.
- **`workgang doctor`** (also under Settings in the GUI) checks Python, git, the repo, Claude Code and authentication, gate commands, agent CLIs, `gh` and the UI build.


[Unreleased]: https://github.com/tomrutter/workgang/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/tomrutter/workgang/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/tomrutter/workgang/releases/tag/v0.1.0
