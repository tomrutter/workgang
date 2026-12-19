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

## Integration checks before main moves

A task's own gate checks the task rebased onto main, in its worktree. Integration checks are a second,
project-level stage that runs on the exact commit that will become main, after the task's gate (and the
reviewer) passed. Use it for slow checks you don't want on every fix attempt (a full suite, a build, e2e tests)
or for checks that scoped gates would miss. It is off until you list commands:

```toml
[gate]
commands = ["pytest -q"]                       # each task's own gate
integration_commands = ["pytest -q -m slow", "npm run build"]
integration_batch_max = 1                      # >1: tasks that queue up during a run share the next candidate
integration_timeout_s = 3600
integration_on_batch_failure = "split"         # or "ask"
integration_keep_days = 14
integration_keep_failed = 10
```

How it works:

- A task whose gate passed waits in the integration queue (its schedule reason says "waiting for integration
  (position n)"). Docs-only changes skip the queue and land as before.
- Workgang builds a candidate from the current main plus the queued task(s), in a fixed, recorded order, in a
  separate worktree (`<worktree_root>/_integration`), on the local branch `workgang/int/M<n>`. It runs the
  integration commands there, one after another, and lands the candidate with the same compare-and-swap as a
  single task. Each task then finishes as usual, with its own rollback point `workgang/pre-<task>`.
- Batching is never forced: with `integration_batch_max > 1`, only tasks that finish their gate while a run is in
  progress share the next candidate. A task whose commits don't apply cleanly on top of the others is dropped
  from the candidate and goes back through its own gate, without using a fix attempt.
- If main moves while the checks run, the candidate is rebuilt and checked again, unless the new commits only
  touch `.workgang/` (Workgang's own records), in which case it is re-applied without re-running the checks.
- Each integration command is recorded as evidence with `stage = "integration"` for every task in the
  candidate, separately from the task's own gate and acceptance checks (`stage = "task"`). A task's landed
  commits may be cherry-picks of the commits its gate checked; Workgang compares their `git patch-id` so the
  task's evidence still applies to what landed.

When the checks fail:

- **One task, on a main that passed before**: the task goes back for repair, with stage `integration`, the
  failing commands, their output and the log paths. This uses a fix attempt.
- **Several tasks**: nobody is blamed. With `"split"` (the default), each task is tried again alone, in the same
  order; one that then fails alone goes back for repair, and its message names the batch. With `"ask"`, the
  tasks are held and one inbox item lets you split, return chosen tasks (`{"action": "return", "tasks": [...]}`)
  or retry the batch.
- **Main itself fails**: if main was never verified (the first run, or after outside commits), the first failure
  runs the same commands on bare main. If main fails too, no task is returned, the queue pauses and the inbox
  says so. Answering the item, or a new commit on main, resumes the queue.
- Every failure is a `merge_op` event with code `integration_failed` and, if notifications are on for
  `error` or `integration_failed`, a notification.

Failed candidates keep their branch and their logs (`.workgang/evidence/integration/M<n>/`, with
`candidate.json`) for `integration_keep_days`, but the newest `integration_keep_failed` failures and any whose
tasks are not finished are always kept. To look at one, run `git switch --detach workgang/int/M12` in a scratch
worktree. `workgang integration prune` applies the rules now; `--all` deletes every finished candidate's branch
and logs. Integration runs survive a restart like merges do: Workgang rebuilds the candidate in the recorded
order, re-runs the checks, or records a landing that already happened.

Rolling back a task (`workgang rollback`) does not re-run any checks; after rolling back one task of a batch,
main can sit at a commit that passed the task's gate but not the integration checks.

In pull request mode (`land = "pr"`), the integration checks run locally on the commit that will be pushed (main
plus the task), one task at a time, before the push. GitHub's own CI (ideally a merge queue or "require branches
to be up to date") guards the order in which pull requests merge.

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
