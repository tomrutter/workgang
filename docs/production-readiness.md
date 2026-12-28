# Production readiness

Workgang is at 0.x. This page says, item by item, how far it is from something you could leave running on work that matters: what it does today, which tests and docs back that, and which planned task will change it. Task ids refer to the current roadmap (goals G1 and G3, in `.workgang/reviews/G1-plan.md` and `.workgang/reviews/G3-plan.md`). If an item says "none", there is no test or document behind it yet.

The page is updated when a task on this list lands, and in full before each release.

## Summary

| Item | Status | Changed by |
|---|---|---|
| [Crash recovery](#crash-recovery) | Partial | T6, T7, T8, T9, T10, T88, T91 |
| [Git idempotency](#git-idempotency) | Partial | T8, T58, T88, T91 |
| [Database migration and backup](#database-migration-and-backup) | Done | T10, T98, T99, T101 |
| [Worktree cleanup](#worktree-cleanup) | Partial | T9 |
| [Secret handling](#secret-handling) | Partial | T12, T34, T59 |
| [Sandbox support](#sandbox-support) | Not started | T33, T34, T36, T37, T79, T93, T96 |
| [Network restrictions](#network-restrictions) | Not started | T34, T36 |
| [Rate-limit handling](#rate-limit-handling) | Partial | T10 |
| [CI and pull-request recovery](#ci-and-pull-request-recovery) | Partial | T10, T58 |
| [Windows, macOS and Linux](#windows-macos-and-linux) | Partial | T75–T81 |
| [Upgrade compatibility](#upgrade-compatibility) | Done for `.workgang/` files | T51, T53 for the API |
| [Data export and deletion](#data-export-and-deletion) | Done | T12, T54, T98, T99, T100, T101 |

"Done" means the behaviour exists, is documented and has tests that exercise it. "Partial" means some of it exists, or it exists without tests for the parts that matter most. "Not started" means there is nothing yet beyond documentation of the gap.

## Crash recovery

**Partial.** When `workgang serve` (or `run`) starts, `Engine.recover()` first reconciles every merge operation left open, oldest first, against the repository. Each one is rolled back, recorded or resumed from the step it reached; nothing is re-run blindly. A rebase left in progress is aborted and redone. A gate verdict that was never recorded means the gate runs again on the same candidate. A rollback tag or compare-and-swap whose main and branch are unchanged lands without re-running the gate. If main or the branch moved, the rollback tag is deleted and the candidate is rebased and validated again. If main already holds the validated commit, the landing is recorded, the primary checkout is synced if it was left behind, and the finish steps run once (ledger, `merged` event, status `done`, spec commit, worktree removal). Pull-request operations check the remote branch, the open pull request and local main the same way. A rollback left unfinished is recorded and finished if main is already at its target, tried again if main has not moved, and stopped with an inbox item otherwise. Every decision is a `reconcile` event. A task left `merging` with no operation is finished if its branch is already on main. Every other `running` or `merging` task goes back to `ready`, with a note telling the resumed session that Workgang restarted. The task keeps its session ID, so the Claude session resumes where it was. Worktrees for tasks that are finished or no longer exist are pruned. The worktree of a task with an open operation is always kept.

Crash tests use named fault points (`src/workgang/faults.py`, the list in design T2 section 9) at every boundary of a merge, pull-request landing, finish and rollback. Each test crashes at one point (an in-process `SimulatedCrash`, or `Popen.kill()` of the rebase, gate or worktree-removal subprocess), restarts on the same repository and database with a reconciliation that itself crashes after its first step, restarts again and runs to the end. It then checks that nothing was lost or landed twice, that main is at the validated commit, that rollback tags, worktrees, branches and the inbox are as after an uninterrupted run, that every operation is closed and that every recorded transition is legal. These run in the normal test suite, so on Windows CI too. Points are armed only by tests, never by configuration.

What is missing: a failing database write is simulated as a crash at that point, not as an error the process survives. There are no tests for failures of the agent process, the worktree, SQLite, the network or the disk (T9, T10).

- Tests: `test_recovery_after_crash`, `test_recovery_finishes_a_merging_task_whose_work_landed` and `test_recovery_sends_an_unlanded_merging_task_back` in `tests/test_engine.py`; the `test_crash_*` tests (one per merge-operation state, in both land modes) and `test_awaiting_pr_is_left_to_polling` in `tests/test_merge_ops.py`; the `test_crash_during_rollback_*` tests in `tests/test_rollback.py`; `tests/test_recovery.py` (one case per fault point, plus a crash during reconciliation with two open operations).
- Docs: "Limits and safety" in [Concepts](concepts.md#limits-and-safety).
- Changed by: T6 (persist merge operations with intent and observed SHAs), T7 (reconcile in-flight merges on restart), T8 (fault injection and crash tests after every merge transition), T9 and T10 (recovery tests for agent, worktree, session, SQLite, auth, rate-limit, network and disk failures).

## Git idempotency

**Partial.** Every change to main happens under one lock, from the primary checkout, which must be on main. Each merge is a persisted operation (`merge_ops` in `state.db`): before every git step Workgang records what it is about to do and the SHAs it expects, and afterwards what it observed, so a restart can tell which steps already happened. The gate rebases the task branch onto a pinned main (aborting the rebase on conflict), runs your checks, tags `workgang/pre-<task>` at that main, and moves main to exactly the validated commit with a compare-and-swap (`git update-ref` with the expected old value), then brings the primary checkout along with `git read-tree -m -u`. A merge either lands whole or not at all. If main moved during the gate, nothing lands and the candidate is validated again. If you have uncommitted edits to a file the landing changes, nothing lands; other edits are kept. Re-running a step after a crash records a landing that already happened instead of repeating it.

Rollback (see [Rollback](concepts.md#rollback)) is a persisted operation of the same kind: a compare-and-swap of main back to the task's `workgang/pre-<task>` tag plus `read-tree`, never `reset --hard`. It refuses to move if uncommitted edits touch a file it would change, reopens the task and every task landed after it, records a `rollback` event with both SHAs, and is reconciled on restart. Its limits are written down: every later commit on main leaves main (including your own and Workgang's record commits), pushed refs, pull requests, external side effects and spend are not reversed, there is no rollback point for tasks landed by pull request, and unfinished tasks that branched after the rollback point still carry the rolled-back work (they are named in a warning).

Crash tests at every fault point, including git and gate subprocesses killed mid-command, are described under [Crash recovery](#crash-recovery).

What is missing: there are no release tests that exercise these guarantees end to end on a real repository with a remote (T58).

- Tests: `test_build_task_merges_to_main`, `test_main_moving_during_the_gate_revalidates_before_landing`, `test_lands_the_validated_commit_not_a_later_branch_tip`, `test_landing_keeps_uncommitted_edits_in_the_primary_checkout` and `test_rollback_reopens` in `tests/test_engine.py`; the `test_land_*` tests in `tests/test_gitops.py`; `tests/test_merge_ops.py`; `tests/test_rollback.py`; `tests/test_recovery.py`; `test_rollback_marks_commits` in `tests/test_ledger.py`; `test_in_scope_task_merges` and `test_gate_rejects_shell_writes_outside_scope_then_widen_merges` in `tests/test_scopes.py`.
- Docs: "The merge gate" and "Rollback" in [Concepts](concepts.md#the-merge-gate).
- Changed by: T8 (fault injection and crash tests), T58 (release tests for git correctness).

## Database migration and backup

**Done.** The runtime database, `.workgang/state.db`, is gitignored SQLite in WAL mode. Columns added since 0.1.0 are added to older databases on open, and the database records its level in `user_version`; a database from a newer Workgang is refused. `workgang upgrade` backs up the whole of `.workgang/`, `state.db` included, into `.git/workgang-backups/` before it changes anything, and restores it byte for byte if any step fails. `workgang backup` takes a consistent backup at any time (SQLite's backup API, with evidence, uploads and a checksummed manifest), a daily automatic one is taken and rotated at `run`/`serve` start, and `workgang restore` checks the manifest, checksums and schema level, refuses while `serve` runs and keeps the current state as a backup first. T10 covers a busy, locked, full, corrupt or missing database at runtime.

- Tests: `tests/test_backup.py` (restore after a corrupted database and after a write interrupted mid-transaction; a newer schema, a bad checksum or a missing file is refused with nothing changed; a backup taken during a merge restores to a state `recover` reconciles, landing once), `tests/test_recovery_runtime.py`, `test_store_migrates_old_schema` in `tests/test_context_questions.py`, `test_newer_database_is_refused` and `test_migration_that_raises_midway_restores_files_and_database` in `tests/test_upgrade.py`.
- Docs: [Your data](backup-and-data.md#backups-and-retention), [Compatibility and upgrades](compatibility.md).
- Changed by: T10 (recovery tests for SQLite failures), T98 (backup and retention design), T99 (`workgang backup` and `restore`), T101 (daily automatic backups).

## Worktree cleanup

**Partial.** A task's worktree and branch are removed when it merges or its pull request merges. A task that ends in `error` keeps its worktree so you can see what went wrong. Removal retries with a growing delay, because on Windows another process may still hold a file open, and falls back to deleting the folder and running `git worktree prune`. On start, worktrees that belong to no live task are pruned.

What is missing: the retry and fallback path and the orphan pruning have no tests. Branches of cancelled or rejected tasks pruned at start are kept (only the folder goes), and there is no command to clean up kept worktrees of failed tasks in bulk.

- Tests: `test_build_task_merges_to_main` (worktree removed after merge), `test_gate_failure_fix_loop_then_error` (worktree kept on error) and `test_pr_landing_ci_feedback_and_merge` (worktree removed after the PR merges) in `tests/test_engine.py`.
- Docs: "The merge gate" in [Concepts](concepts.md#the-merge-gate).
- Changed by: T9 (recovery tests for worktree failures).

## Secret handling

**Partial.** Workgang reads API keys from the environment and never writes them to `config.toml`. In endpoint mode it passes on only the key variable you name, and clears `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and the cloud-provider switches from the session's environment so they can't leak to another endpoint. The web server compares its token in constant time and generates one when it listens beyond localhost.

What is missing: sessions inherit the rest of Workgang's environment, so any secret in it is visible to them (see the [threat model](https://github.com/tomrutter/workgang/blob/main/SECURITY.md#threat-model)). Transcripts, events and gate output are stored and shown without redaction. No test checks that keys stay out of the database, logs or ledger. A `server.token` set in `config.toml` is committed with that file.

- Tests: `test_endpoint_env_uses_the_named_key_and_clears_workgangs_own` and `test_endpoint_needs_url_and_a_set_key_variable` in `tests/test_auth.py`; `test_api_key_mode_refuses_without_a_key` and `test_endpoint_mode_passes_env_and_keeps_cost` in `tests/test_claude_runner.py`; `test_token_required` in `tests/test_server.py`.
- Docs: [Configuration](configuration.md#authentication), [Remote access](remote-access.md), [SECURITY.md](https://github.com/tomrutter/workgang/blob/main/SECURITY.md), the [security review](security-review.md).
- Changed by: T12 (redaction in the task timeline and export), T34 (restricted profile that denies environment variables by default), T59 (release tests for security).

## Sandbox support

**Not started.** Sessions are not sandboxed. They run as your user, with your environment and network access. The per-kind allowlist decides which tools and commands run, not what they do, and write scopes govern what lands on main rather than isolating the session. Other agent CLIs run with whatever their own flags allow.

- Tests: none for isolation. The allowlist and write-scope checks are tested (`test_permissions` in `tests/test_units.py`; `test_edit_outside_scope_asks_and_widen_persists` and `test_allow_once_grants_only_that_file` in `tests/test_scopes.py`; `test_permission_request_and_grant` in `tests/test_engine.py`), but they are not a sandbox.
- Docs: [What a write scope doesn't do](write-scopes.md#what-a-write-scope-doesnt-do), the [threat model](https://github.com/tomrutter/workgang/blob/main/SECURITY.md#threat-model), the [security review](security-review.md) (what each profile enforces, with tests).
- Changed by: T33 (decide the security profiles and sandbox technology), T34 (restricted profile, deny by default), T36 (sandboxed profile that runs sessions in a container), T37 (independent security review).

## Network restrictions

**Not started.** Workgang does not restrict network access. A session can reach the network through any tool or command it is allowed to run, including your test suite.

- Tests: none.
- Docs: the [threat model](https://github.com/tomrutter/workgang/blob/main/SECURITY.md#threat-model) and [What a write scope doesn't do](write-scopes.md#what-a-write-scope-doesnt-do) state the gap.
- Changed by: T34 (the restricted profile denies network access by default), T36 (container sandbox).

## Rate-limit handling

**Partial.** When a Claude session reports a usage or rate limit (from the SDK's rate-limit information, or an error that says so), the task goes back to `ready` with a note, and scheduling pauses until the reset time, or for `limits.usage_limit_backoff_min` minutes when no reset time is given. Every waiting task then shows the `usage_limit` reason.

What is missing: detection for other agent CLIs depends on their output and is not tested, and the only tests use a scripted runner or a faked SDK client; none replays a real rate-limit response or a limit hit in the middle of a merge.

- Tests: `test_usage_limit_pauses_scheduling` in `tests/test_engine.py`; `test_runner_nudges_then_errors_on_limit` in `tests/test_claude_runner.py`; `test_paused_mode_and_usage_limit` in `tests/test_scheduler.py`.
- Docs: "Limits and safety" in [Concepts](concepts.md#limits-and-safety).
- Changed by: T10 (recovery tests for rate limits).

## CI and pull-request recovery

**Partial.** With `git.land = "pr"`, the gate pushes the branch and opens a pull request. Workgang polls it: failing checks go back to the session with the failed log, up to `pr.ci_retries` times, and then to your inbox; review comments go to the session; a closed pull request puts the task in `error` with an inbox item; a merged one finishes the task and removes its worktree. A task waiting on its pull request is not running, so it survives a restart unchanged and polling picks it up again. A failed `gh` call is recorded as a warning and tried again on the next poll.

What is missing: there are no tests for `gh` failures, network outages or a restart while a pull request is open, and the real `gh` CLI is never called in tests (a fake stands in).

- Tests: `test_pr_landing_ci_feedback_and_merge` and `test_pr_closed_goes_to_error` in `tests/test_engine.py`; `test_github_status_parsing` and `test_doctor_pr_mode_needs_a_remote` in `tests/test_integrations.py`.
- Docs: [Reviewer and pull requests](review-and-pull-requests.md#landing-work-as-pull-requests).
- Changed by: T10 (network failures), T58 (release tests for git correctness). No task is dedicated to pull-request recovery.

## Windows, macOS and Linux

**Partial.** Workgang is developed on native Windows. CI runs the whole test suite on Windows, macOS (Apple silicon) and Ubuntu with Python 3.11, 3.12 and the newest release, and the end-to-end demonstrations on all three. Platform needs are handled in code and tested: Windows worktree-removal retries and line endings; macOS symlinked temp folders, case-insensitive and NFD file names, Command Line Tools and PATH checks in `workgang doctor`; whole process trees stopped on timeouts and interrupts; open-file and path-length limits. [Platform support](platforms.md) lists every feature with the CI job and tests behind it.

What is missing: nobody has tried it by hand on a real Mac yet (T81); Intel Macs aren't in CI; the Windows take-over terminal (ConPTY), desktop notifications on Windows and Linux, the real `gh` CLI and real third-party agent CLIs have no automated tests; the sandboxed profile isn't built (T36, T79).

- Tests: the whole suite, run by `.github/workflows/ci.yml` on `windows-latest`, `macos-latest` and `ubuntu-latest`; `tests/test_platform_paths.py`, `test_platform_processes.py`, `test_doctor_macos.py`; the demonstrations in `e2e.yml`.
- Docs: [Platform support](platforms.md), [Installation](installation.md#prerequisites).
- Changed by: T75 (macOS and Python 3.11 to the newest release in CI), T76 (macOS paths), T77 (processes, terminal and locking), T78 (notifications and doctor), T79 (sandbox on macOS), T80 (support matrix), T81 (hand smoke test on a Mac).

## Upgrade compatibility

**Done** for the `.workgang/` file formats. Goal, plan and task files and `config.toml` record a schema version. Older files are read with a warning; newer ones are refused. `workgang upgrade` migrates older files, shows every change first, backs up and restores on failure, and commits the result in one commit. The policy for 0.x releases is written down.

What is not covered: fixtures exist only for files written by 0.1.0, and the HTTP API, CLI output and MCP tools have no versioning or compatibility promise yet.

- Tests: `tests/test_upgrade.py` (every test), including `test_upgrades_every_prior_schema_and_the_result_loads`, `test_dry_run_changes_nothing_on_disk`, `test_result_that_does_not_load_is_rolled_back`, `test_refuses_off_main_and_dirty_files` and `test_newer_files_are_refused`.
- Docs: [Compatibility and upgrades](compatibility.md).
- Changed by: T3 (landed). T51 and T53 (a stable, versioned local API) for everything that isn't a file format.

## Data export and deletion

**Done.** `workgang data` inspects, exports, purges and resets runtime data ([Your data](backup-and-data.md)). Exports are redacted, and prompt bodies and transcripts are left out unless asked. Purge deletes by category and date for finished tasks, then checkpoints the WAL and vacuums, so deleted text doesn't stay in the database files. With `--backups` it also removes the backups that could still hold it. Reset removes all runtime state after confirmation, taking a backup first. `[retention]` settings prune finished tasks' data per category once a day at `run`/`serve` start, after a daily automatic backup with rotation. `workgang backup` and `restore` (T99) take and put back a full or redacted backup.

- Tests: `tests/test_data_commands.py`, including a canary string that, once purged, is found in no file under `.workgang/` or the backups folder (WAL included).
- Docs: [Your data](backup-and-data.md), [Compatibility and upgrades](compatibility.md).
- Changed by: T12 (task timeline, JSON export and redaction), T54 (export and automation hooks), T100 (`workgang data` inspect, export, purge and reset), T101 (retention settings, automatic backups and rotation).
