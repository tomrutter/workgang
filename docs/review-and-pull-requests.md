# Reviewer and pull requests

## Four kinds of evidence

A task reaching `done` means it landed on main. Before it lands, up to four separate things have to say yes, and
Workgang keeps them apart rather than folding them into one verdict:

| Evidence | What says yes | Runs on | Turn it on |
|---|---|---|---|
| **Task gate** | rebase, write scope, `gate.commands` (and scoped groups), required acceptance `command` checks | the task's own commit, rebased onto main, in its worktree | always on |
| **Integration gate** | `gate.integration_commands` | a *candidate*: the current main plus this task (and possibly others queued with it) | [list integration commands](#integration-checks-before-main-moves) |
| **Reviewer** | a separate, read-only agent session approves the diff | the task's diff, before the task gate | [`gate.reviewer`](#a-reviewer-before-the-merge-gate) |
| **Human acceptance** | a person passes (or waives) each required `human` acceptance check | the task (a verdict counts for the check's version, not one commit) | [`human` checks](concepts.md#evidence-before-merge-human-checks-and-waivers) in the task |

Each answers a different question. The task gate says the change works on its own. The integration gate says it
still works combined with whatever else is landing. The reviewer is a second opinion on the change itself. Human
acceptance is your call on what no command can check. A task can pass its own gate and still fail integration
(another change it meets on main), and a reviewer's approval never stands in for a failing check.

The board shows a small badge per evidence that applies to a task (`task ✓`, `integration …`, `review ✗`,
`human ·`, where `·` means not run yet), and the task page has an **Evidence** panel with one card for each:

- **Task gate**: passed or failed, the commit it checked and, if the task landed inside a batch as a
  cherry-pick, the commit it landed as (and whether the patch is the same, so the evidence still applies), or the
  stage it failed at (`rebase`, `scope`, `gate`, `acceptance`, ...).
- **Integration gate**: off, not run yet, queued (with the position), held, running, passed or failed, the
  candidate (`M<n>`) and its SHA, and each integration command with a link to its log. *Skipped* means the stage
  was on but the task landed without a candidate (a docs-only change).
- **Reviewer**: off, running, approved or asked for changes, with the reviewer's comments.
- **Human acceptance**: each human check and whether it is passed, waived or waiting for you. The full acceptance
  panel below it has every check's evidence and the waive button.

Failed integration candidates that included the task are listed under the cards, and the board's
**Integration gate** line opens the project-wide list: each candidate's tasks and their outcome, the failing
commands, the kept branch `workgang/int/M<n>`, links to its logs and `candidate.json`, and a command that checks
the branch out in a scratch worktree (`git worktree add --detach ../m12-inspect workgang/int/M12`).

The same data is in the API: `GET /api/tasks/<id>` returns `gates` (`task`, `integration`, `review`, `human`, each
with a `state`), `/api/state` adds a short `gates` to each task that reached a gate and an `integration` summary,
`GET /api/integration` lists the queue and the failed candidates, and
`GET /api/integration/<M-id>/files/<name>` serves a kept log or `candidate.json`.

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
tasks are not finished are always kept. To look at one, open it in a scratch worktree (`git worktree add --detach
../m12-inspect workgang/int/M12`, or `git switch --detach workgang/int/M12` in a worktree you already have); the
UI lists the failed candidates with that command and links to their logs (see
[Four kinds of evidence](#four-kinds-of-evidence)). `workgang integration prune` applies the rules now; `--all` deletes every finished candidate's branch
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
