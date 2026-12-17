# Changelog

All notable changes to Workgang are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and Workgang uses [Semantic Versioning](https://semver.org/). While the version is 0.x, minor releases may change the `.workgang/` file formats; any such change is called out here.

## [Unreleased]

## [0.2.0] - 2026-12-17

Workgang now fits into Claude Code from both sides: a plugin gives any Claude Code session skills and MCP tools for driving a Workgang project, and `workgang migrate` moves the plans and tasks a repository already keeps into Workgang.

**Highlights**

- Install the Claude Code plugin with `/plugin marketplace add tomrutter/workgang`, then `/plugin install workgang@workgang`. Claude can then read the board, answer the inbox with you, plan work and act on tasks. The plugin starts Workgang with `uvx`, so it doubles as an install path.
- `workgang migrate` finds existing work in Task Master, Backlog.md, spec-kit, Kiro, superpowers, Matt Pocock's skills, CCPM, BMAD, TODO.md checklists, roadmaps and GitHub issues. It shows you what it found before importing anything.

### Added

- A Claude Code plugin for working with a Workgang project from an ordinary Claude Code session. Its skills teach the data model (`workgang-model`), planning a task graph (`workgang-plan`) and driving a project (`workgang-orchestrate`); its MCP server gives Claude tools for the board, tasks, the inbox and planning. Install it from this repository's marketplace (`/plugin marketplace add tomrutter/workgang`); it starts the server with `uvx`, so it can also serve as a way to get Workgang. See [Claude Code plugin](https://tomrutter.github.io/workgang/claude-code-plugin/).
- `workgang mcp`: the stdio MCP server, usable without the plugin (`claude mcp add --scope user workgang -- workgang mcp`). It talks to a running `workgang serve` over HTTP when there is one, and to the project directly otherwise.
- `workgang skills install|list|path`: copy the plugin's skills into `~/.claude/skills` (or a project's `.claude/skills`).
- `workgang migrate` brings a repository's existing plans and tasks into Workgang. Local parsing handles Task Master, Backlog.md, spec-kit, Kiro specs, superpowers plans, Matt Pocock's `.scratch` issues, CCPM epics, BMAD stories, `.claude/plans` todo lists, TODO-style checklists and, with `--github-issues`, open GitHub issues, keeping their dependencies. Roadmaps, PRDs and other prose become a planning task whose Claude Code session proposes draft tasks for you to approve. It is a dry run unless you pass `--apply`, never changes the source files, and records what it imported in `.workgang/migrated.json` so later runs only add new work. A new `workgang-migrate` skill walks a Claude Code session through it. See [Migrating existing work](https://tomrutter.github.io/workgang/migrating/).

### Fixed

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
