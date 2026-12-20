<p align="center">
  <img src="https://raw.githubusercontent.com/tomrutter/workgang/main/docs/assets/img/logo.svg" width="56" height="56" alt="">
</p>

<h1 align="center">Workgang</h1>

<p align="center">
  <strong>A controlled, reviewable workflow for Claude Code sessions: plans you approve, one worktree per task, your decisions in one inbox, and a merge gate in front of main that runs your checks.</strong>
</p>

<p align="center">
  <a href="https://github.com/tomrutter/workgang/actions/workflows/ci.yml"><img src="https://github.com/tomrutter/workgang/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/tomrutter/workgang/releases"><img src="https://img.shields.io/github/v/release/tomrutter/workgang?include_prereleases&sort=semver" alt="Latest release"></a>
  <a href="https://pypi.org/project/workgang/"><img src="https://img.shields.io/pypi/v/workgang" alt="PyPI"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-1D2B36" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-1D2B36" alt="Windows, macOS, Linux">
  <a href="https://github.com/tomrutter/workgang/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-4C8A3F" alt="MIT license"></a>
</p>

<p align="center">
  <a href="https://tomrutter.github.io/workgang/">Website</a> ·
  <a href="#quickstart">Quickstart</a> ·
  <a href="https://pypi.org/project/workgang/">PyPI</a> ·
  <a href="https://tomrutter.github.io/workgang/">Docs</a> ·
  <a href="https://github.com/tomrutter/workgang/blob/main/CHANGELOG.md">Changelog</a> ·
  <a href="https://github.com/tomrutter/workgang/blob/main/CONTRIBUTING.md">Contributing</a>
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/tomrutter/workgang/main/docs/assets/img/demo.gif" width="860" alt="Workgang's board, a question answered in the inbox, and the task graph updating as work moves on">
</p>

## Why Workgang

Running several Claude Code sessions on one repository is easy to start and hard to control: who decided what, which changes reached `main`, and what was checked before they did. Workgang turns a goal into a workflow you can review at every step. What it guarantees today:

- **Persistent plans.** A planning session turns your goal into a **graph of tasks** (build, grill me, write a doc for review, wait for external data). Goals, plans, task specs and the decision log are markdown files committed under `.workgang/`, so they survive restarts and show up in your history. Nothing runs until you approve the plan.
- **Scoped execution.** Each task gets its **own git worktree and branch**. Every tool call a Claude session makes is checked against an **allowlist** for its kind of task, and a task's **write scope** decides which of its changes can land without you. These rules govern what happens and what lands; they are not a sandbox (see below).
- **Human decisions.** When a session needs you (a question, a review, a permission, an error) it **parks** and Workgang carries on with everything else. Your answers land in one **inbox** and are recorded in `.workgang/context/decisions.md` for later sessions.
- **A gate in front of main.** Finished work is rebased onto `main`, checked with **your own gate commands** (skipped by default when only docs changed) and the write-scope check, optionally read by a reviewer session, tagged as a **rollback point** and fast-forwarded. Failures go back to the session that made them. With `git.land = "pr"` it opens a pull request instead.
- **Bounded spend.** Every run gets a spending cap, and a **ledger** shows cost by day, task and area of the codebase.

A local web GUI shows the board, the task graph and live session activity, and lets you **take over** any session in a real terminal. Workgang is built for native Windows, and works on macOS and Linux too.

**What these guarantees don't cover yet.** Sessions are not sandboxed: they run as your user, and an allowed command can read files, reach the network and write outside its worktree. Verification today means your gate commands passing; acceptance criteria in a task spec guide the session and the optional reviewer, but nothing checks them mechanically. On the roadmap:

- evidence-based acceptance: structured checks in task specs, commit-bound evidence and audited waivers required before merge (T13–T17);
- integration validation: gating several tasks' combined changes before they land (T19);
- landing with a compare-and-swap ref update, and merge operations recorded durably and reconciled after a crash (T5–T7);
- restricted and sandboxed security profiles (T33–T36).

[Production readiness](https://github.com/tomrutter/workgang/blob/main/docs/production-readiness.md) gives the current state of each area, with the tests behind it and the task that will change it.

## Quickstart

You need Git, Python 3.11+, [Claude Code](https://docs.claude.com/en/docs/claude-code) (`claude` on your PATH) and an Anthropic API key in `ANTHROPIC_API_KEY`.

```powershell
uv tool install workgang           # or: pipx install workgang, or: pip install workgang

workgang demo --open               # a throwaway repo and a scripted runner: no tokens spent
```

The demo opens the GUI on a sample plan, with a live question waiting in the inbox. When you're ready, point Workgang at a real project:

```powershell
cd C:\code\my-project              # a git repo, checked out on main
workgang init                       # creates .workgang/ and commits it
notepad .workgang\config.toml       # set your gate commands, e.g. ["pytest -q"]
workgang serve --open               # http://127.0.0.1:8765
```

Click **New goal**, describe what you want, and approve the plan Workgang proposes. More in [Getting started](https://github.com/tomrutter/workgang/blob/main/docs/getting-started.md).

The package on [PyPI](https://pypi.org/project/workgang/) includes the built web UI, so you don't need Node.js. To run from source instead, see [Installation](https://github.com/tomrutter/workgang/blob/main/docs/installation.md#from-source).

## Screenshots

| Board | Inbox |
|---|---|
| [<img src="https://raw.githubusercontent.com/tomrutter/workgang/main/docs/assets/img/board.webp" alt="Board: tasks grouped into Needs you, Working, Up next and Finished">](https://raw.githubusercontent.com/tomrutter/workgang/main/docs/assets/img/board.webp) | [<img src="https://raw.githubusercontent.com/tomrutter/workgang/main/docs/assets/img/inbox.webp" alt="Inbox: a live question from Claude with option tiles and a code preview">](https://raw.githubusercontent.com/tomrutter/workgang/main/docs/assets/img/inbox.webp) |
| **Task graph** | **Ledger** |
| [<img src="https://raw.githubusercontent.com/tomrutter/workgang/main/docs/assets/img/graph.webp" alt="Task graph with the critical path outlined">](https://raw.githubusercontent.com/tomrutter/workgang/main/docs/assets/img/graph.webp) | [<img src="https://raw.githubusercontent.com/tomrutter/workgang/main/docs/assets/img/ledger.webp" alt="Ledger: per-mode caps, spend per day and cost by area">](https://raw.githubusercontent.com/tomrutter/workgang/main/docs/assets/img/ledger.webp) |

## How it works

```mermaid
flowchart LR
  G[Goal] --> P[Planning session]
  P -->|you approve| D[Task graph]
  D --> W1[Task in its own worktree]
  D --> W2[Task in its own worktree]
  W1 -->|question, review, permission| I[Your inbox]
  I -->|answer| W1
  W1 --> M{Merge gate: rebase + tests}
  W2 --> M
  M -->|pass| Main[main, with a rollback tag]
  M -->|fail| W1
```

- **Attended mode** puts the work that needs you first. **Unattended mode** runs only work that doesn't, and collects the rest in your inbox, so you can leave it running overnight with a cap on tasks and spend.
- Plans and task specs are markdown files committed to your repo under `.workgang/`. Runtime state lives in a gitignored SQLite file.
- Sessions talk to Workgang through an in-process MCP server (`ask_user`, `request_review`, `propose_tasks`, `complete_task`, `report_blocked`, `share_note`), and every tool call is checked against a per-kind allowlist. You can message a running session, or all of them, without stopping it.
- Sessions are not sandboxed. They run as your user, and an allowed tool or command can read files, reach the network and write outside its worktree. Write scopes govern which changes can land on `main`; they don't isolate a session. See the threat model in [SECURITY.md](https://github.com/tomrutter/workgang/blob/main/SECURITY.md#threat-model).
- Optional: a read-only **reviewer** session before the gate, **pull requests** instead of local merges (CI failures and review comments go back to the session), a **model per task** with escalation after a failed fix, other agent CLIs (**Codex, Gemini, Copilot**), and **webhook or desktop notifications**.
- `workgang doctor` checks git, Claude Code, authentication, your gate commands and the UI, and says how to fix what's missing.
- A **Claude Code plugin** (skills plus an MCP server) lets any Claude Code session read, plan and drive a Workgang project: `/plugin install workgang --marketplace tomrutter/workgang`.
- **Migration** from Task Master, Backlog.md, spec-kit, Kiro, superpowers, Matt Pocock's skills, CCPM, BMAD, TODO.md checklists, roadmaps and GitHub issues: `workgang migrate`.

Read [Concepts](https://github.com/tomrutter/workgang/blob/main/docs/concepts.md) for the full picture.

## Documentation

The same pages make up the [website](https://tomrutter.github.io/workgang/), with search and light and dark modes.

| | |
|---|---|
| [Installation](https://github.com/tomrutter/workgang/blob/main/docs/installation.md) | Prerequisites, installing from PyPI or from source, upgrading |
| [Platform support](https://github.com/tomrutter/workgang/blob/main/docs/platforms.md) | What CI tests on Windows, macOS and Linux, feature by feature, and what is untested |
| [Getting started](https://github.com/tomrutter/workgang/blob/main/docs/getting-started.md) | The demo, your first goal, the headless CLI |
| [Concepts](https://github.com/tomrutter/workgang/blob/main/docs/concepts.md) | Goals, plans, tasks, modes, the merge gate, lean sessions, live questions, permissions |
| [Configuration](https://github.com/tomrutter/workgang/blob/main/docs/configuration.md) | `config.toml`, authentication modes, limits, the SDK pin |
| [Write scopes](https://github.com/tomrutter/workgang/blob/main/docs/write-scopes.md) | Keeping tasks to their part of a monorepo, and what scopes don't do |
| [Ledger and caps](https://github.com/tomrutter/workgang/blob/main/docs/ledger-and-caps.md) | Tracking spend and making unattended mode safe |
| [Models, effort and other agents](https://github.com/tomrutter/workgang/blob/main/docs/models-and-agents.md) | Per-task models, escalation after failed fixes, Codex / Gemini / Copilot CLIs |
| [Reviewer and pull requests](https://github.com/tomrutter/workgang/blob/main/docs/review-and-pull-requests.md) | A read-only reviewer before the gate; landing work as PRs with CI feedback |
| [Messages, notes and notifications](https://github.com/tomrutter/workgang/blob/main/docs/messages-and-notes.md) | Steering running sessions, notes between sessions, webhook and desktop alerts |
| [Remote access](https://github.com/tomrutter/workgang/blob/main/docs/remote-access.md) | Checking in from your phone |
| [Migrating existing work](https://github.com/tomrutter/workgang/blob/main/docs/migrating.md) | Import plans and tasks from Task Master, Backlog.md, spec-kit, TODO.md and more |
| [Claude Code plugin](https://github.com/tomrutter/workgang/blob/main/docs/claude-code-plugin.md) | Skills and an MCP server that let any Claude Code session read, plan and drive a Workgang project |
| [GitHub Actions (optional)](https://github.com/tomrutter/workgang/blob/main/docs/github-actions.md) | Scheduled, unattended runs with no machine left on; local runs stay the recommended way |
| [Compatibility and upgrades](https://github.com/tomrutter/workgang/blob/main/docs/compatibility.md) | Versioned `.workgang/` formats and `workgang upgrade` |
| [Production readiness](https://github.com/tomrutter/workgang/blob/main/docs/production-readiness.md) | An honest status of crash recovery, sandboxing, secrets, platforms and more, with the tests behind each |
| [Design decisions](https://github.com/tomrutter/workgang/blob/main/docs/PLAN.md) | Why Workgang is built the way it is |

## Status

Workgang is **alpha** (0.x). The core loop is covered by 100+ tests on Windows and Linux, and the file formats under `.workgang/` may still change between minor versions. See [Production readiness](https://github.com/tomrutter/workgang/blob/main/docs/production-readiness.md) for what is and isn't ready, and the [changelog](https://github.com/tomrutter/workgang/blob/main/CHANGELOG.md).

## Contributing

Bug reports, ideas and pull requests are welcome. Start with [CONTRIBUTING.md](https://github.com/tomrutter/workgang/blob/main/CONTRIBUTING.md); for help using Workgang see [SUPPORT.md](https://github.com/tomrutter/workgang/blob/main/SUPPORT.md), and report security issues as described in [SECURITY.md](https://github.com/tomrutter/workgang/blob/main/SECURITY.md). Everyone taking part is expected to follow the [Code of Conduct](https://github.com/tomrutter/workgang/blob/main/CODE_OF_CONDUCT.md).

## License

Workgang is released under the [MIT License](https://github.com/tomrutter/workgang/blob/main/LICENSE). Third-party components bundled in the built UI are listed in [THIRD_PARTY_NOTICES.md](https://github.com/tomrutter/workgang/blob/main/THIRD_PARTY_NOTICES.md).

Workgang drives [Claude Code](https://docs.claude.com/en/docs/claude-code) through the [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview). Those are Anthropic products under Anthropic's own terms, which you accept separately when you install and use them. Workgang is an independent project and is not affiliated with or endorsed by Anthropic.
