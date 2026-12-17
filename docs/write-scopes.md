# Write scopes (monorepos)

A task or a plan can carry a write scope: globs of the paths it may change, such as `packages/api/**` or `docs/api/*.md`. Tasks inherit their plan's default. Scopes are enforced three ways:

1. The session's briefing states its scope.
2. Edit-tool writes outside it become an inbox request: **allow this file**, **widen scope**, or **deny**.
3. The merge gate checks the branch's actual diff, which catches shell writes too. An out-of-scope change goes back to the session to undo. If the session can't, you can widen the scope and merge, or reject the task.

Tasks whose scopes overlap don't run at the same time (`scope.avoid_overlap`). The planner is told to give each build task a scope.

Set scopes with `workgang task P1 "..." --scope "packages/api/**"`, `workgang plan G1 "..." --scope "packages/**"`, or in the task view.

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
