# Production readiness

Workgang is at 0.x. This page says, item by item, how far it is from something you could leave running on work that matters: what it does today, which tests and docs back that, and what is still open. Task ids refer to the current roadmap (goals G1 and G3, in `.workgang/reviews/G1-plan.md` and `.workgang/reviews/G3-plan.md`).

The page is updated when a task on this list lands, and in full before each release. This version is for **0.3.0**. Tests are named as `file::test` under `tests/`. The **release tests** in `tests/acceptance/` check the release gates from section 7 of the external review, one named test per gate (plan P9, tasks T57–T61). They run with the normal suite (`python -m pytest -q`) on Windows, macOS and Linux in CI, on the scripted fake backend, so they need no provider and spend nothing.

## Summary

| Item | Status | Release tests | Still open |
|---|---|---|---|
| [Workflow correctness](#workflow-correctness) | Done | `acceptance/test_workflow.py` | — |
| [Crash recovery](#crash-recovery) | Done | `acceptance/test_git.py` (restart after every merge transition) | Power loss and kill tests on Windows |
| [Git idempotency](#git-idempotency) | Done | `acceptance/test_git.py` | — |
| [Database migration and backup](#database-migration-and-backup) | Done | — | — |
| [Worktree cleanup](#worktree-cleanup) | Partial | `acceptance/test_git.py` (concurrent worktrees) | Removal retry and fallback untested; no bulk clean-up |
| [Secret handling](#secret-handling) | Done under `restricted` and `sandboxed` | `acceptance/test_security.py` | `trusted-local` passes your environment, by design |
| [Sandbox support](#sandbox-support) | Partial | `acceptance/test_security.py` (docs check) | No Claude backend in the sandbox; real-Mac check (T81); outside review |
| [Network restrictions](#network-restrictions) | Partial | — | `restricted` stops network tools, not programs |
| [Cost and limits](#cost-and-limits) | Done | `acceptance/test_cost.py` | — |
| [Rate-limit handling](#rate-limit-handling) | Done | — | Other CLIs' wording beyond the recorded responses |
| [CI and pull-request recovery](#ci-and-pull-request-recovery) | Partial | — | The real `gh` CLI is never called in tests |
| [Backend compatibility](#backend-compatibility) | Done | `acceptance/test_backends.py` | Real third-party agent CLIs untested |
| [Windows, macOS and Linux](#windows-macos-and-linux) | Partial | All of `tests/acceptance/`, in CI on each OS | Hand smoke test on a real Mac (T81) |
| [Upgrade compatibility](#upgrade-compatibility) | Done | — | — |
| [Data export and deletion](#data-export-and-deletion) | Done | `acceptance/test_security.py` (no secrets in exports) | — |

"Done" means the behaviour exists, is documented and has tests that exercise it. "Partial" means some of it exists, or it exists without tests for the parts that matter most. "Not started" means there is nothing yet beyond documentation of the gap. [What needs a person](#what-needs-a-person-before-and-after-030) lists the checks no automated test can make.

## Workflow correctness

**Done.** Tasks start only when every dependency has finished, plans with a dependency cycle are refused (and a cycle in hand-written specs no longer stops the scheduler), a task waiting on a mandatory human decision or a failed required acceptance check never merges, evidence is bound to the commit it tested so any new commit needs new evidence, and a rejected or cancelled task is only run again by an explicit `reopen`. Each holds across a restart.

- Release tests: `acceptance/test_workflow.py::test_a_task_cannot_start_before_all_its_required_dependencies_are_complete`, `::test_a_cyclic_plan_is_rejected`, `::test_a_task_with_an_unresolved_mandatory_human_decision_cannot_merge`, `::test_a_task_with_a_failed_required_acceptance_check_cannot_merge`, `::test_a_changed_commit_invalidates_prior_test_evidence` and `::test_a_rejected_task_cannot_be_silently_rescheduled`.
- Other tests: `test_acceptance.py`, `test_planlint.py`, `test_scheduler.py`, `test_contracts.py`, `test_integration_gate.py`.
- Docs: "Acceptance checks" and "The merge gate" in [Concepts](concepts.md#the-merge-gate), [Reviewer and pull requests](review-and-pull-requests.md#four-kinds-of-evidence).

## Crash recovery

**Done.** When `workgang serve` (or `run`) starts, `Engine.recover()` first reconciles every merge operation left open, oldest first, against the repository. Each one is rolled back, recorded or resumed from the step it reached; nothing is re-run blindly. A rebase left in progress is aborted and redone. A gate verdict that was never recorded means the gate runs again on the same candidate. A rollback tag or compare-and-swap whose main and branch are unchanged lands without re-running the gate. If main or the branch moved, the rollback tag is deleted and the candidate is rebased and validated again. If main already holds the validated commit, the landing is recorded, the primary checkout is synced if it was left behind, and the finish steps run once. Pull-request operations, integration candidates and rollbacks are reconciled the same way. Every decision is a `reconcile` event. Every other `running` or `merging` task goes back to `ready` with a note, and keeps its session ID so the session resumes where it was.

Failures of the environment are handled too (T9, T10, T91): runs left open by a killed Workgang are closed, a session that died waiting for a live answer keeps its question, a worktree deleted by hand is recreated from its branch, a session the agent no longer knows starts fresh, a busy or locked `state.db` is waited for and a result lost to it is reclaimed, a full disk puts the task back to `ready` instead of in error, network drops are retried without using a fix attempt, and a lock file left by a killed git is cleared.

Crash tests use named fault points (`src/workgang/faults.py`) at every boundary of a merge, pull-request landing, integration, finish and rollback: each crashes at one point, restarts, crashes once more during reconciliation, restarts again and checks the end state against an uninterrupted run. The end-to-end tests kill real processes: Workgang during git calls, git itself mid-rebase and around `update-ref`, Workgang in a large SQLite write, pull-request polling and push, and a full disk; a nightly soak kills Workgang at random seeded points.

What is not covered: a power loss or operating-system crash (lost writes that SQLite or git had not synced) is not simulated. The real-process kill tests for git are POSIX only (the git stand-in is a shell script), and the full-disk test needs Linux tmpfs; on Windows the in-process crash tests cover the same points.

- Release tests: `acceptance/test_git.py::test_restart_after_every_merge_transition_reaches_a_consistent_final_state` and `::test_every_merge_transition_has_a_restart_case`.
- Other tests: `test_recovery.py::test_crash_at_fault_point_then_restart`, `::test_every_fault_point_has_a_crash_test`, `::test_crash_during_reconciliation_with_two_open_ops` and `::test_crash_during_integration_then_restart`; the `test_crash_*` tests in `test_merge_ops.py`; `test_rollback.py::test_crash_during_rollback_is_reconciled_on_restart`; `test_recovery_runtime.py` (for example `::test_killed_mid_session_resumes_after_restart`, `::test_session_result_lost_to_a_locked_database_is_reclaimed`, `::test_worktree_creation_on_a_full_disk_puts_the_task_back_not_in_error`, `::test_network_down_gives_up_after_three_retries`); `test_gitops.py::test_a_killed_gits_stale_lock_in_a_task_worktree_is_cleared_once`; `e2e/test_kill_git.py`, `e2e/test_kill_sqlite.py`, `e2e/test_kill_disk_full.py`, `e2e/test_kill_soak.py` and `e2e/test_demo_crash.py::test_kill_during_merge_and_recovery`.
- Docs: "Limits and safety" in [Concepts](concepts.md#limits-and-safety).

## Git idempotency

**Done.** Every change to main happens under one lock, from the primary checkout, which must be on main. Each merge is a persisted operation (`merge_ops` in `state.db`): before every git step Workgang records what it is about to do and the SHAs it expects, and afterwards what it observed, so a restart can tell which steps already happened. The gate rebases the task branch onto a pinned main (aborting the rebase on conflict), runs your checks, tags `workgang/pre-<task>` at that main, and moves main to exactly the validated commit with a compare-and-swap (`git update-ref` with the expected old value), then brings the primary checkout along with `git read-tree -m -u`. A merge either lands whole or not at all. If main moved during the gate, nothing lands and the candidate is validated again. If you have uncommitted edits to a file the landing changes, nothing lands; other edits are kept. Tasks with overlapping write scopes don't run at the same time; tasks allowed to overlap that conflict go back to their session with a clear conflict state.

Rollback (see [Rollback](concepts.md#rollback)) is a persisted operation of the same kind: a compare-and-swap of main back to the task's `workgang/pre-<task>` tag plus `read-tree`, never `reset --hard`. It refuses to move if uncommitted edits touch a file it would change, reopens the task and every task landed after it, records a `rollback` event with both SHAs, and is reconciled on restart. Its limits are written down: every later commit on main leaves main, pushed refs, pull requests, external side effects and spend are not reversed, and there is no rollback point for tasks landed by pull request.

- Release tests: `acceptance/test_git.py::test_two_independent_tasks_finish_concurrently_without_corrupting_each_others_worktrees`, `::test_conflicting_tasks_with_overlapping_scopes_are_serialised`, `::test_conflicting_tasks_allowed_to_overlap_produce_a_clear_conflict_state`, `::test_target_branch_change_during_validation_never_lands_the_stale_candidate`, `::test_restart_after_every_merge_transition_reaches_a_consistent_final_state` and `::test_rollback_restores_the_target_branch_to_the_expected_prior_commit_and_records_it`.
- Other tests: `test_engine.py::test_main_moving_during_the_gate_revalidates_before_landing`, `::test_lands_the_validated_commit_not_a_later_branch_tip` and `::test_landing_keeps_uncommitted_edits_in_the_primary_checkout`; the `test_land_*` tests in `test_gitops.py`; `test_merge_ops.py`; `test_rollback.py`; `test_integration_gate.py`; `e2e/test_demo_independent.py` and `e2e/test_demo_conflict.py`.
- Docs: "The merge gate" and "Rollback" in [Concepts](concepts.md#the-merge-gate).

## Database migration and backup

**Done.** The runtime database, `.workgang/state.db`, is gitignored SQLite in WAL mode. It records its level in `user_version` and is upgraded in place when it opens, after a backup; a database from a newer Workgang is refused. `workgang upgrade` backs up the whole of `.workgang/`, `state.db` included, before it changes anything, and restores it byte for byte if any step fails. `workgang backup` takes a consistent backup at any time (SQLite's backup API, with evidence, uploads and a checksummed manifest), a daily automatic one is taken and rotated at `run`/`serve` start, and `workgang restore` checks the manifest, checksums and schema level, refuses while `serve` runs and keeps the current state as a backup first. A busy, locked, full or interrupted database at run time is covered under [Crash recovery](#crash-recovery).

- Tests: `test_backup.py` (`::test_restore_after_a_corrupted_database`, `::test_restore_after_a_write_interrupted_mid_transaction`, `::test_a_newer_schema_or_a_bad_checksum_is_refused_and_nothing_changes`, `::test_backup_taken_during_a_merge_restores_to_a_state_recover_reconciles`), `test_recovery_runtime.py`, `e2e/test_kill_sqlite.py`, `test_context_questions.py::test_store_migrates_old_schema`, `test_upgrade.py::test_newer_database_is_refused` and `::test_migration_that_raises_midway_restores_files_and_database`.
- Docs: [Your data](backup-and-data.md#backups-and-retention), [Compatibility and upgrades](compatibility.md).

## Worktree cleanup

**Partial.** A task's worktree and branch are removed when it merges or its pull request merges. A task that ends in `error` keeps its worktree so you can see what went wrong. Cancelling or rejecting a task deletes its branch, even when the worktree is already gone, and a restart deletes branches a cancelled or rejected task left behind. Removal retries with a growing delay, because on Windows another process may still hold a file open, and falls back to deleting the folder and running `git worktree prune`. On start, worktrees that belong to no live task are pruned (the integration worktree is spared). A crash during worktree removal at the end of a merge is reconciled on restart.

What is missing: the retry-and-fallback path of worktree removal has no direct test, and there is no command to clean up the kept worktrees of failed tasks in bulk.

- Release tests: `acceptance/test_git.py::test_two_independent_tasks_finish_concurrently_without_corrupting_each_others_worktrees`.
- Other tests: `test_engine.py::test_build_task_merges_to_main`, `::test_gate_failure_fix_loop_then_error` and `::test_pr_landing_ci_feedback_and_merge`; `test_recovery_runtime.py::test_worktree_deleted_by_hand_is_recreated_from_its_branch`, `::test_cancel_after_the_worktree_was_deleted_by_hand_deletes_the_branch` and `::test_restart_deletes_the_branch_a_dead_cancel_left_behind`; `test_integration_gate.py::test_prune_orphans_spares_the_integration_worktree`; the worktree-removal fault points in `test_recovery.py`.
- Docs: "The merge gate" in [Concepts](concepts.md#the-merge-gate).

## Secret handling

**Done under `restricted` and `sandboxed`.** Workgang reads API keys from the environment and never writes them to `config.toml`; `workgang serve` refuses a `server.token` in the committed config. Under `restricted`, sessions, gate commands and acceptance checks get a minimal environment plus the agent's own credential and the names in `security.env`; under `sandboxed`, the container gets the same set, passed by name, never on its command line. Secrets are redacted from events when they are written and again on export: known key and token formats, values of secret-looking variables and assignments, `security.env` values, `Authorization` headers and URL passwords. Gate and acceptance output is redacted before it is stored as evidence.

What is not covered: under `trusted-local`, sessions inherit your whole environment, by design. In a restricted Claude session the *names* of blanked variables still arrive, with empty values (accepted finding L2). Redaction works on known shapes and named values, so a secret in an unusual format that a session prints can still be stored.

- Release tests: `acceptance/test_security.py::test_secrets_are_not_written_to_task_logs_event_payloads_or_exported_diagnostics` (the database and its WAL, evidence logs, `workgang data export`, `events --json`, `state save` and a redacted backup, with the most revealing options).
- Other tests: `security/test_env_and_secrets.py`, `security/test_host_credentials.py`, `test_timeline.py::test_export_of_a_task_that_saw_a_fake_key_has_no_trace_of_it`, `test_auth.py::test_endpoint_env_uses_the_named_key_and_clears_workgangs_own`, `e2e/test_demo_restricted.py::test_restricted_unattended_run` (a canary secret never reaches the database, logs or an export).
- Docs: [Security profiles](security-profiles.md), [Configuration](configuration.md#authentication), the [security review](security-review.md), [SECURITY.md](https://github.com/tomrutter/workgang/blob/main/SECURITY.md).

## Sandbox support

**Partial.** Workgang has three security profiles. `trusted-local` and `restricted` don't sandbox anything: sessions run as your user, and under `restricted` the allowlist decides which commands run, not what they do, so an allowed test command runs the repository's code with your rights. Write scopes govern what lands on main rather than isolating the session. The `sandboxed` profile runs agent CLI sessions, their gate commands and acceptance checks in a Docker or rootless Podman container on Linux, and on macOS through Docker Desktop, OrbStack, colima, Podman machine or Rancher Desktop: only the worktree, a read-only shared git directory and the configured paths are mounted, with all capabilities dropped, no new privileges, resource limits and a read-only root. An internal security review (T37) found two critical and five high issues; all are fixed, and every medium, low and info finding is fixed or accepted with its reason.

What is missing: the sandboxed profile doesn't run Claude Code sessions yet (CLI agents only), and isn't available on native Windows. The real-container tests run in CI on Linux only; on macOS they are skipped (no runtime on the CI runners), so the sandbox on a real Mac rests on T79's doctor checks and the hand smoke test (T81). No outside security review has been done.

- Release tests: `acceptance/test_security.py::test_documentation_does_not_describe_diff_checking_as_process_sandboxing`, `::test_a_denied_tool_call_cannot_be_performed_through_the_normal_agent_tool_route` and `::test_a_denied_write_never_reaches_the_worktree_or_main`.
- Other tests: `security/test_container.py` (`::test_the_container_is_launched_confined`, `::test_a_real_container_has_no_way_out`), `test_sandbox.py::test_real_container_cannot_read_outside_its_mounts_or_reach_the_network`, `::test_real_container_runs_the_gate_commands` and `::test_real_container_cannot_move_shared_refs`; `security/test_paths_and_symlinks.py`, `security/test_shell_and_allowlist.py`, `test_profiles.py`; `e2e/test_demo_restricted.py::test_sandboxed_unattended_run`.
- Docs: [Security profiles](security-profiles.md), the [security review](security-review.md), [What a write scope doesn't do](write-scopes.md#what-a-write-scope-doesnt-do), the [threat model](https://github.com/tomrutter/workgang/blob/main/SECURITY.md#threat-model).

## Network restrictions

**Partial.** With `security.network = false`, the `restricted` profile turns off web tools, MCP servers other than Workgang's and network commands (`curl`, `wget`, `ssh`, `git push` and so on, also through launchers), and the `sandboxed` profile starts the container with `--network none`, so nothing in it can reach the network. Under every profile, sessions are refused commands and web fetches aimed at Workgang's own API; the per-run control key is the real protection there.

What is missing: under `restricted`, programs a session is allowed to run (your test suite, a build script) can still open connections; only `sandboxed` stops that. With the network on, a container uses the runtime's default bridge and can reach your LAN and the host gateway (accepted finding L3).

- Tests: `test_profiles.py::test_network_and_workgang_commands` and `::test_network_off_sees_through_launchers`; `security/test_shell_and_allowlist.py`; `security/test_container.py::test_network_on_still_uses_the_default_bridge_never_the_host` and `::test_a_real_container_has_no_way_out`; `test_sandbox.py::test_real_container_cannot_read_outside_its_mounts_or_reach_the_network`; `e2e/test_demo_restricted.py::test_restricted_unattended_run`.
- Docs: [Security profiles](security-profiles.md), the [security review](security-review.md).

## Cost and limits

**Done.** Every run records where its cost came from: `reported` by the backend, `estimated` from Workgang's versioned price table, `unavailable` or `local`. An unknown cost is never shown or counted as $0: totals say how many runs they leave out, and a run whose cost is unknown counts against dollar caps at the allowance it started with. Beside the dollar caps there are caps on wall-clock minutes, model turns and tokens per session, task, mode and day, and a daily task count. A session that uses up its allowance is stopped and parked in the inbox to be resumed; a daily cap stops new tasks from starting but lets a started one resume.

- Release tests: `acceptance/test_cost.py::test_session_cap_stops_or_parks_the_session_as_documented`, `::test_daily_cap_prevents_new_tasks_from_starting`, `::test_daily_task_cap_still_lets_a_started_task_resume`, `::test_missing_usage_is_labelled_unavailable_not_zero_spend` and `::test_local_model_session_is_not_evidence_that_compute_was_free`.
- Other tests: `test_ledger.py`, `test_service.py::test_board_task_and_commit_costs_carry_their_source_label`; `e2e/test_demo_restricted.py::test_restricted_unattended_run` (a turn budget parks the long task).
- Docs: [Ledger and caps](ledger-and-caps.md).

## Rate-limit handling

**Done.** When a session reports a usage or rate limit, or a sign-in failure, the task goes back to `ready` with an inbox note and scheduling pauses until the reset time, which is read from the provider's own words ("resets 3pm (Europe/London)", "try again in 4 days 2 hours", "retry in 39.8s", a clock time), or for `limits.usage_limit_backoff_min` minutes when none is given. The recognisers are checked against recorded responses from Claude Code, Gemini and Codex, replayed through both the Claude SDK backend and the CLI backend.

What is not covered: other agent CLIs' wording beyond the recorded responses, and a limit that arrives in the middle of a merge's gate commands.

- Tests: `test_provider_replay.py` (`::test_text_is_classified_and_its_reset_time_read`, `::test_cli_backend_parks_the_task`, `::test_claude_sdk_backend_parks_the_task`); `test_engine.py::test_usage_limit_pauses_scheduling`, `::test_rate_limit_with_retry_after_parks_with_an_inbox_note_and_resumes_by_itself` and `::test_rate_limit_without_a_reset_time_estimates_and_retry_lifts_it`; `test_scheduler.py::test_paused_mode_and_usage_limit`.
- Docs: "Limits and safety" in [Concepts](concepts.md#limits-and-safety).

## CI and pull-request recovery

**Partial.** With `git.land = "pr"`, the gate pushes the validated commit with an explicit lease and opens a pull request. Workgang polls it: failing checks go back to the session with the failed log, up to `pr.ci_retries` times, and then to your inbox; review comments go to the session; a closed pull request puts the task in `error` with an inbox item; a merged one finishes the task and updates local main with a compare-and-swap. A task waiting on its pull request survives a restart, and a pull-request merge operation is reconciled like a local one. GitHub being unreachable when the pull request is opened or polled is retried, and kills during polling and push are tested.

What is missing: the real `gh` CLI is never called in tests (a fake stands in), so changes in its output or GitHub's API would only show in use.

- Tests: `test_engine.py::test_pr_landing_ci_feedback_and_merge` and `::test_pr_closed_goes_to_error`; `test_recovery_runtime.py::test_github_unreachable_when_opening_the_pull_request_is_retried`, `::test_github_unreachable_while_polling_keeps_the_pull_request_open` and `::test_gh_network_errors_are_classified`; `e2e/test_kill_git.py::test_interrupt_pr_polling_and_push`; the pull-request cases of `test_merge_ops.py` and `test_recovery.py`; `test_integrations.py::test_github_status_parsing`.
- Docs: [Reviewer and pull requests](review-and-pull-requests.md#landing-work-as-pull-requests).

## Backend compatibility

**Done.** The engine drives every agent through one backend protocol (`workgang.runner.protocol`) with declared capabilities, and the scheduler has no backend-specific branches for ordinary lifecycle operations. A backend that lacks a capability, such as structured questions, says so on the agents page, in `workgang doctor` and on its inbox items, and actions that need it are disabled.

What is not covered: real third-party agent CLIs (Codex, Gemini, Copilot) are exercised only through a stand-in CLI and recorded responses.

- Release tests: `acceptance/test_backends.py::test_a_fake_backend_exercises_start_progress_question_failure_cancellation_and_completion`, `::test_a_backend_lacking_structured_questions_reports_that_limitation_clearly` and `::test_the_scheduler_has_no_backend_specific_conditionals_for_ordinary_lifecycle_operations`.
- Other tests: `test_backend_contract.py`, `test_sdk_contract.py`, `test_claude_runner.py`.
- Docs: [Models, effort and other agents](models-and-agents.md).

## Windows, macOS and Linux

**Partial.** Workgang is developed on native Windows. CI runs the whole test suite, the release tests included, on Windows, macOS (Apple silicon) and Ubuntu with Python 3.11, 3.12 and the newest release, and the end-to-end demonstrations on all three. Platform needs are handled in code and tested: Windows worktree-removal retries and line endings; macOS symlinked temp folders, case-insensitive and NFD file names, Command Line Tools and PATH checks in `workgang doctor`; whole process trees stopped on timeouts and interrupts; open-file and path-length limits; the sandboxed profile's VM checks on macOS (T79). [Platform support](platforms.md) lists every feature with the CI job and tests behind it.

What is missing: nobody has tried it by hand on a real Mac yet (T81); Intel Macs aren't in CI; the sandboxed profile isn't available on native Windows; the Windows take-over terminal (ConPTY), desktop notifications on Windows and Linux, the real `gh` CLI and real third-party agent CLIs have no automated tests.

- Tests: the whole suite, run by `.github/workflows/ci.yml` on `windows-latest`, `macos-latest` and `ubuntu-latest`; `test_platform_paths.py`, `test_platform_processes.py`, `test_doctor_macos.py`; the macOS cases in `test_sandbox.py` (`::test_doctor_names_the_vm_and_checks_the_shared_folder`); the demonstrations in `e2e.yml`.
- Docs: [Platform support](platforms.md), [Installation](installation.md#prerequisites).

## Upgrade compatibility

**Done.** Goal, plan and task files and `config.toml` record a schema version (schema 2 in 0.3.0). Older files are read with a warning; newer ones are refused. `workgang upgrade` migrates older files, shows every change first, backs up and restores on failure, and commits the result in one commit. The HTTP API is versioned under `/api/v1`, with an OpenAPI 3.1 document and a written compatibility policy; the old `/api/...` paths stay as aliases for the rest of 0.x. The policy for 0.x releases is written down.

- Tests: `test_upgrade.py` (every test), including `::test_upgrades_every_prior_schema_and_the_result_loads` (projects written by 0.1.0 and 0.2.0), `::test_dry_run_changes_nothing_on_disk`, `::test_result_that_does_not_load_is_rolled_back`, `::test_refuses_off_main_and_dirty_files` and `::test_newer_files_are_refused`; `test_server.py::test_api_schema_is_valid_openapi`; `test_service.py::test_registry_is_consistent`.
- Docs: [Compatibility and upgrades](compatibility.md), [HTTP API](api.md#compatibility-policy).

## Data export and deletion

**Done.** `workgang data` inspects, exports, purges and resets runtime data ([Your data](backup-and-data.md)). Exports are redacted, and prompt bodies and transcripts are left out unless asked. Purge deletes by category and date for finished tasks, then checkpoints the WAL and vacuums, so deleted text doesn't stay in the database files. With `--backups` it also removes the backups that could still hold it. Reset removes all runtime state after confirmation, taking a backup first. `[retention]` settings prune finished tasks' data per category once a day. `workgang export` and `GET /api/v1/export` export a run as versioned JSON, and `[hooks]` posts selected events, redacted and optionally signed, to your own endpoint.

- Release tests: `acceptance/test_security.py::test_secrets_are_not_written_to_task_logs_event_payloads_or_exported_diagnostics`.
- Other tests: `test_data_commands.py`, including `::test_purge_leaves_no_trace_in_any_file` (a canary string that, once purged, is found in no file under `.workgang/` or the backups folder, WAL included); `test_integrations.py::test_export_contents_and_cli` and `::test_hook_payload_redaction_retries_and_signature`; `test_engine.py::test_automation_hooks_post_selected_events_redacted_and_signed`.
- Docs: [Your data](backup-and-data.md), [HTTP API](api.md), [Compatibility and upgrades](compatibility.md).

## What needs a person, before and after 0.3.0

These checks can't be made by the automated tests, or are deliberately left for later:

- **Hand smoke test on a real Mac (T81).** Install, the demo, a real goal with Claude Code, and the sandboxed profile under a real container runtime. Until then macOS rests on CI runners.
- **Real container runtimes.** The real-container tests (`security/test_container.py`, the `real_sandbox` tests in `test_sandbox.py`, `e2e/test_demo_restricted.py::test_sandboxed_unattended_run`) skip when no Docker or Podman runtime is running. CI runs them on Linux with Docker; rootless Podman and Docker Desktop, OrbStack, colima or Podman machine on macOS have not been run by hand.
- **Benchmarks (T49, T50).** Parked by Tom: there is no serial-versus-parallel benchmark yet, and no spend on one.
- **An outside security review.** Only the internal review (T37) and the adversarial and release tests have been done.
- **Release sign-off (T63).** Tom signs off 0.3.0 and pushes the tag.
