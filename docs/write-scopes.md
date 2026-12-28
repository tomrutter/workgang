# Write scopes (monorepos)

A task or a plan can carry a write scope: globs of the paths it may change, such as `packages/api/**` or `docs/api/*.md`. Tasks inherit their plan's default. An empty scope means anywhere. Paths in `scope.always` (by default `.workgang/reviews/**`) are writable whatever the scope says.

A write scope is change governance: it decides which changes can land on main without you, and sends the rest to you. It is not a sandbox and does not isolate the session. See [What a write scope doesn't do](#what-a-write-scope-doesnt-do).

Scopes are applied in three places:

1. The session's briefing states its scope.
2. For Claude sessions, a write through the Edit, Write, MultiEdit or NotebookEdit tools to a path outside the scope is refused and becomes an inbox request: **allow this file**, **widen scope**, or **deny**. Other agent CLIs don't get this check.
3. The merge gate lists the files the task's branch changes against main (after committing any uncommitted work) and compares them with the scope. This catches changes made through shell commands too. An out-of-scope change goes back to the session to undo. If the session can't, you can widen the scope and merge, or reject the task.

Tasks whose scopes overlap don't run at the same time (`scope.avoid_overlap`). The planner is told to give each build task a scope.

Set scopes with `workgang task P1 "..." --scope "packages/api/**"`, `workgang plan G1 "..." --scope "packages/**"`, or in the task view.

## What a write scope doesn't do

The merge gate looks at the branch's diff, after the session has run. It decides what reaches main; it can't undo what the session did on the way. A write scope does not:

- **Stop reads.** With the default allowlists, sessions can read any file your user account can, inside or outside the repository: `Read`, `Glob`, `Grep` and `Bash(cat *)` are allowed with no path restriction.
- **Stop network calls.** A session can reach the network through any tool or command it is allowed to run, such as a test suite or `npm run`.
- **Stop writes outside the worktree through shell commands.** Edit-family tools are confined to the worktree, but an allowed command such as `Bash(uv run pytest*)` runs a program with your user's rights, and that program can write anywhere. Those writes never show up in the branch's diff, so the gate can't see them.
- **Undo external side effects.** Anything a session did beyond its branch (deleted files elsewhere, pushed to a remote, called an API, spent money on a service) has already happened by the time the gate runs.
- **See ignored files.** The gate checks what git commits. Files matched by `.gitignore` inside the worktree are not part of the diff.

Sessions run as your user, on your machine, with the tools you allowed for their kind of task. What limits them today is the per-kind [allowlist](concepts.md#tools-and-permissions) and your answers to permission requests, not the write scope. [Security profiles](security-profiles.md) add more: `restricted` checks every tool call and passes a minimal environment, and `sandboxed` runs agent CLIs in a container. See also the threat model in [SECURITY.md](https://github.com/tomrutter/workgang/blob/main/SECURITY.md#threat-model).

## Per-package gate checks

`[[gate.scoped]]` blocks run package-specific checks only when a task touched that package:

```toml
[[gate.scoped]]
name = "api"
paths = ["packages/api/**"]
commands = ["uv run --directory packages/api pytest -q"]

[[gate.scoped]]
name = "web"
paths = ["packages/web/**"]
commands = ["npm --prefix packages/web test"]
```

The `name` of each block is also an **area** in the [ledger](ledger-and-caps.md).
