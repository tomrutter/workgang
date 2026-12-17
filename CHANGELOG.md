# Changelog

All notable changes to Workgang are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and Workgang uses [Semantic Versioning](https://semver.org/). While the version is 0.x, minor releases may change the `.workgang/` file formats; any such change is called out here.

## [Unreleased]

## [0.1.0] - 2026-12-17

First public version.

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


[Unreleased]: https://github.com/tomrutter/workgang/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/tomrutter/workgang/releases/tag/v0.1.0
