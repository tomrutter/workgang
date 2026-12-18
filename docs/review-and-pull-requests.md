# Reviewer and pull requests

## A reviewer before the merge gate

Turn on a read-only reviewer, and every finished build task is read by a separate session before the gate
runs its checks:

```toml
[gate]
reviewer = true
reviewer_kinds = ["build"]
reviewer_model = ""        # "" = the task's own model; e.g. "opus" for a stronger second opinion
```

The reviewer gets the task's spec, the author's summary and the list of changed files, and reads the change
with `git diff`, `git log` and `git show`. It can't edit files or run anything else
(`[permissions.reviewer]`). It ends with a verdict: **approve** sends the task on to the merge gate;
**changes** sends its comments back to the author's session as a fix attempt (it counts towards
`gate.max_fix_attempts`, and can trigger a [model escalation](models-and-agents.md#moving-up-a-tier-when-a-fix-fails)).
The reviewer's cost is added to the task's.

## Landing work as pull requests

By default the gate fast-forwards your local `main`. For a team repository, land each task as a pull request
instead:

```toml
[git]
land = "pr"
remote = "origin"

[pr]
ci_retries = 2               # failing CI goes back to the session this many times, then to your inbox
review_comments = "agent"    # or "inbox": review feedback comes to you instead
poll_s = 60
draft = false
delete_branch = true
```

This needs the [GitHub CLI](https://cli.github.com/) logged in (`gh auth login`, or `GH_TOKEN`); Workgang
never stores a token. What happens:

1. The task finishes and passes the gate as usual (rebased onto the remote's `main`, tests run locally).
2. Workgang pushes `workgang/<task>` and opens a pull request. The task shows as **PR open**, and its
   dependants wait.
3. Every `poll_s` seconds it checks the PR:
   - **Checks failed:** the failing checks and, for GitHub Actions, their failed-step logs go to the task's
     session, which fixes, commits and finishes again; the push updates the same PR. After `ci_retries`
     rounds the task goes to your inbox.
   - **Review feedback:** new review comments, inline comments and change requests go to the session the
     same way (or to your inbox with `review_comments = "inbox"`).
   - **Merged:** Workgang updates `main` from the remote, records the commits in the ledger, deletes the
     branch and marks the task done.
   - **Closed without merging:** the task goes to `error`.

Workgang's own record commits (task files and the decision log under `.workgang/`) are made on your local
`main`; in PR mode they're replayed on top of the remote's `main` and travel with the next pull request.
Rollback tags aren't used in PR mode: undo a merged pull request on GitHub.

PR mode is also what the optional [GitHub Actions](github-actions.md) set-up uses, for scheduled runs with no
machine left on.
