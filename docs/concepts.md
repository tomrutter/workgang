# Concepts

Workgang runs Claude Code sessions as a workflow you can review: plans persist as files in your repository ([goals, plans and tasks](#goals-plans-and-tasks)), each task runs in its own worktree under a per-kind allowlist and an optional [write scope](write-scopes.md), decisions that need you wait in the inbox, and work reaches main only through [the merge gate](#the-merge-gate). Verification means your gate commands pass, and optionally integration checks on the combined change, a reviewer agent and your own verdict on human checks, each shown separately ([four kinds of evidence](#four-kinds-of-evidence)). Sessions are not sandboxed; what is and isn't built yet is tracked in [Production readiness](production-readiness.md).

## Goals, plans and tasks

A **goal** is what you want. A **plan** is one way of getting there, made of **tasks** that depend on each other. A planning session proposes the tasks as drafts plus a review document; when you approve, the drafts become live.

| Concept | Where it lives |
|---|---|
| Goals, plans, task specs (title, kind, deps, acceptance criteria and checks, outcome) | `.workgang/goals/`, `.workgang/plans/P*/plan.md`, `.workgang/plans/P*/tasks/T*.md`, committed to main |
| Project context | `.workgang/context/global.md` and `standing.md` (yours, in every briefing) and `decisions.md` (append-only log of answers and approvals; briefings get the relevant entries) |
| Review documents | `.workgang/reviews/<task>.md`, merged into main once approved |
| Runtime state (statuses, events, inbox, spend) | `.workgang/state.db` (SQLite, gitignored) |
| Live snapshot | `.workgang/STATUS.md` (generated, gitignored) |
| Worktrees | `~/.workgang/worktrees/<repo>/<task>` on branch `workgang/<task>` |
| Rollback points | tags `workgang/pre-<task>` on main (local landings only; see [Rollback](#rollback)) |

You can edit task files by hand; Workgang picks up the changes on its next start.

Each of these files records its format version as `schema:` in its front matter (`schema =` in `config.toml`). After upgrading Workgang, `workgang upgrade` brings older files up to date; see [Compatibility and upgrades](compatibility.md).

**Task kinds:**

| Kind | What the session does |
|---|---|
| `plan` | Breaks a goal into tasks and proposes them for your review |
| `build` | Changes code in its worktree; its branch goes through the merge gate |
| `grill` | Asks you questions until a decision is clear, and records the answers |
| `review` | Writes a document for you to approve, with inline comments |
| `external` | Waits for something outside Workgang, such as data from a colleague, which you mark as received |

### Acceptance checks

Besides the narrative "Acceptance criteria" in its body, a task can list structured checks in its front matter:

```yaml
acceptance:
- id: tests
  kind: command
  command: python -m pytest -q
  required: true
- id: columns
  description: The CSV columns match the finance sign-off
  kind: human
  required: true
- id: naming
  description: Names follow the rest of src/export
  kind: review
  required: false
```

| Key | Meaning |
|---|---|
| `id` | Unique within the task: 1–64 letters, digits, `.`, `_` or `-` |
| `kind` | `command` (a shell command; exit code 0 passes), `human` (a person confirms it) or `review` (advisory: recorded, but it never satisfies `required`, so it can't be required) |
| `command` | Command checks only |
| `description` | What the check shows; needed for `human` and `review` checks |
| `required` | Default `true` (`false` for review checks) |

Invalid checks (an unknown key, a duplicate id, a command check without a command, a required review check, ...) are refused with a message naming the task file and the check, whether they come from a file, the API, MCP or a planner's proposal. Every build task should have at least one `command` check: one without is accepted, but the task carries a warning (`acceptance_warnings` in the API) and a planner proposing it is told. A check's *version* is a SHA-256 of its definition without the description, so rewording a description doesn't change it while changing the command does. The merge gate runs each `command` check in the task's worktree after the rebase, on the candidate commit, once `gate.commands` pass (with `gate.timeout_s`). Each run is stored as *evidence*: the check id and version, the command, start and finish times, exit status, the tested commit SHA, the session and merge operation, and whether the check is required. The last 20 KB of output is kept in `state.db` and the full log (up to 1 MB) in `.workgang/evidence/<task>/`, which is gitignored. Evidence is never changed or deleted, and it counts only for the commit it tested: a new or amended commit on the branch, or an edited command, makes it stale. Re-running the gate on the same commit reuses a passing result instead of running the check again. Evidence rows carry a `stage`: `task` for the task's own gate and acceptance checks, `integration` for the optional [integration checks](review-and-pull-requests.md#integration-checks-before-main-moves) run on the candidate that lands, so the two never mix.

#### Evidence before merge, human checks and waivers

A session calling `complete_task` no longer makes a task `done` on its own: the merge gate enforces the task's checks on the candidate commit.

- A **required `command` check** that fails, times out or can't run sends the task back to its session for a fix, like a failed gate command, with the check's output in the message (stage `acceptance`). Nothing lands. After `gate.max_fix_attempts` the task goes to error, and the inbox item lists the failing checks.
- A **required `human` check** becomes an inbox item once the gate has passed. The merge operation waits in `AWAITING_CHECKS` and the task stays `merging` (the board says it is waiting for you). Nothing holds the merge lock meanwhile, so other tasks keep landing. Answer with **Pass**, **Fail** or **Waive**. A pass lands the validated commit as it is if main and the branch haven't moved; otherwise the gate rebases and validates it again. A fail sends the task back for a fix with your note, and the check is asked again on the next candidate. A person's verdict is evidence too (actor `user`). It counts for the check's version, not one commit, so a rebase doesn't ask you again. A merge waiting on a check survives a restart, and cancelling or taking over the task ends the wait at once.
- **Waivers.** Only a person can waive a check, and the reason is mandatory. Waive a check from its inbox item (or from the error item of failed command checks: **Waive and merge**), with `POST /api/tasks/<id>/checks/<check>/waive` `{"reason": "...", "by": "..."}`, or with `workgang waive T12 tests --reason "..."`. The waiver is an immutable evidence row bound to the task, the check id and the check's version. It survives rebases, but an edit to the check needs a new waiver. It is logged in `.workgang/context/decisions.md` and as a `waiver` event recording who, when and why. Agents can't waive or answer human checks: the MCP `respond` tool refuses them.
- `review` checks are advisory, and checks with `required: false` are recorded but never block. Tasks without `acceptance:` checks merge exactly as before. A task whose branch changes nothing has nothing to land, so its checks aren't run.

**Seeing where a task stands.** The task page lists each check with its state (passed, failed, timed out, could not run, stale, not run yet, waived, awaiting you, or advisory for review checks), the commit it was tested on, the exit code, when it ran, the tail of its output and a link to the full log; a waiver shows who waived it, when and why, and a check can be waived from there. Board tickets carry a badge (`checks 2/3`: required checks passing or waived) coloured by the overall state. `GET /api/tasks/<id>` returns the same under `acceptance` (and `/api/state` a per-task `acceptance_summary`), `GET /api/tasks/<id>/evidence/<n>/log` the full log, `workgang checks T12` (or `workgang show T12`, `--json` for either) prints it, `workgang status` adds a `checks:` line per task, and the MCP `get_task` tool includes it.

### Interface contracts

When one task builds on an interface another task defines (an API description, a schema, a shared type file), say so with contracts instead of waiting for the whole producing task. A task lists the files it hands over under `produces:` and the files it builds on under `consumes:`. The path is the contract; any file type works:

```yaml
produces:
- api/openapi.yaml
- path: api/events.md
  check: python tools/check_events.py   # optional; a command check in the acceptance format, or a mapping
consumes:
- db/schema.sql
```

- `consumes:` adds an implicit dependency on the path's producer: the graph, cycle detection, the critical path and the board's counts include it, without a `depends_on` entry.
- A consumed contract is **ready when its file is on main**. The producer can land it early, while it keeps working: `Engine.publish_contract(task, paths)` takes the files from the task's worktree, checks they are listed in its `produces:` and inside its write scope, runs their `check:` (recorded as evidence), and commits just those files on main. The consumer becomes `ready` then. A dependency named in `depends_on` still waits until that task is `done`. A blocked consumer's reason says which contract it waits for.
- When a consumer's session starts it records the blob SHA of each contract it consumes (a `contract_pin` event).
- **Changing a published contract** that a started consumer built on is a decision for a person. When the producer finishes with a different version, its merge waits (`needs_input`) on a review item in the inbox that lists the changed contracts and the affected consumers. **Approve** lands it: unfinished consumers get a message saying what changed, consumers that already landed each raise a review item in the inbox naming them (acknowledge it once you have checked the landed work against the new version; the note goes into `decisions.md`), and the approval goes into `decisions.md`. **Request changes** or **Reject** sends the producer back with a note to restore the published version. If no consumer has started yet, the change lands without asking. A contract's `check:` also runs before the producer's merge gate; a failure sends the task back for a fix (stage `contract`).
- **Re-validation.** Before a consumer lands, Workgang compares the contracts it pinned with main. If one changed since (an approved change) and the consumer's branch does not have the new version yet, the consumer goes back to its session once, with a message to rebase, re-read the contract and check its work against it (a `contract_recheck` event). A consumer that has not started yet simply starts from the new version. A consumer already past this point (waiting on a human check, a pull request open) is re-validated by the merge gate, which rebases onto main and runs every check again. The gate records the consumed contracts' blob SHAs on the candidate it validated (`contracts` in the merge step and a `contract_versions` event), so the evidence says which version the work was checked against.
- `GET /api/tasks/<id>` returns a `contracts` section: each produced contract with its consumers and whether they built on an older version, and each consumed contract with its producer, the pinned and current versions.
- Plan lint reports a consumed path that no task produces, a path with several producers, a produced path outside the producer's write scope and a task consuming its own contract, all as errors.

### Sizing and uncertainty

A task can say how big and how risky it looks, next to its relative `estimate`. All four keys are optional:

```yaml
estimate: 1.5
size: m                 # xs, s, m, l or xl
uncertainty: high       # low, medium or high: how unsure the approach is
risk: medium            # low, medium or high: the cost of getting it wrong
expected_files:         # paths or globs it should change (a forecast, not a limit)
- src/parser/**
- tests/test_parser.py
```

Planners pass the same keys to `propose_tasks`; `POST`/`PATCH /api/tasks` and the MCP `create_task`/`edit_task` tools take them as a `sizing` object (`POST` also accepts them flat). Plan lint warns about a size above `[lint] max_size` (default `m`, so `l` and `xl` warn), a high-uncertainty build task with no spike before it (an ancestor that is a `grill` or `review` task, or whose title says "spike"), a high-risk build task without a `human` or `review` acceptance check, more `expected_files` than `[lint] max_expected_files` (default 20), and expected files outside the write scope.

To accept a warning for one task, add a `Lint allow:` line to its body (`lint_allow` in `propose_tasks`) with the rule ids or families and, after a colon, why: `Lint allow: size.large: one atomic migration`. The listed warnings are left out for that task. Errors can't be allowed this way; they still need an explicit override when the plan is approved.

When a task finishes, Workgang records what it actually took next to the estimate, under `actual:` in the task file and as `actuals` in the API: `duration_s` (the run time of its sessions), `cost_usd` and `files_changed` (distinct files its merge changed; left out when unknown, as for a pull request merged on GitHub).

**Statuses:** `draft`, `blocked`, `ready`, `running`, `needs_input`, `waiting_external`, `merging`, `pr_open`, `done`, `rejected`, `error`, `cancelled`.

### Plan critique

Optionally (`[plan] critique = true`, off by default), a second opinion reads each proposal before you do. After a planner proposes its drafts, Workgang starts a fresh session with a critic's briefing (and optionally another agent or model, `critique_agent` and `critique_model`; see [Configuration](configuration.md#plan-critique)). It gets the planner's brief, the drafts and the lint findings, can read the repository, and looks for missing migration or compatibility work, missing tests, unclear interfaces between tasks, hidden shared files, tasks too big or too small, and unstated assumptions.

The critic is read-only: it runs with the reviewer's permissions and can't write files. It never edits, approves or rejects the plan. Its objections go on the plan review in the inbox, as advisory `critique` entries beside the lint findings (and under `critique` in the item and in `GET /api/tasks/<id>`); they never block approval. If the critic fails, or can't run (no budget left, or in unattended mode an agent that reports no cost while a dollar cap is set), the review arrives anyway with a note saying so.

The cost is one extra session for every proposal, including revised ones, and the review waits until the critic finishes.

## Modes

- **Attended:** tasks that need you (grill, review) are picked first; builds keep running up to the concurrency cap.
- **Unattended:** only `build` and `plan` tasks start. Anything that needs you parks as `needs_input` and frees its slot.
- **Paused:** nothing new starts.

Within a mode, ready tasks are ordered by:

1. plan priority, then task priority;
2. an overdue `deadline` first (earliest deadline first), within the same priority;
3. critical-path length (the longest remaining chain of dependants);
4. how much unfinished work waits on the task (its downstream count), so tasks that unblock the most go first;
5. age.

A task's `deadline` is optional front matter: an ISO date (`deadline: 2027-01-31`, due at the end of that day) or date-time (`2027-01-31T17:00`, local time unless it names a zone). A deadline that has not passed yet changes nothing.

With `limits.reserve_for_unblockers = true` (or a number of slots), one slot is kept for a short task (estimate 1 or less) that other unfinished tasks wait on: when such a task is ready, a bigger task that would take the last free slot waits instead (reason `reserved_slot`). The reserve never takes the only slot, and a running unblocker already fills it.

Every task that is not running says why, and when tasks compete for slots the reason names the ranking rule that decided (`ranked_by` in its detail: `plan_priority`, `priority`, `deadline`, `critical_path`, `unblocks`, `age`, or `human_first` in attended mode).

## The merge gate

When a build task finishes: commit leftovers → rebase onto main → run `gate.commands` (skipped for docs-only changes) → wait for your approval if the branch changes [control files](configuration.md#changes-to-control-files-need-your-approval) → tag `workgang/pre-<task>` → move main to the validated commit with a compare-and-swap (`git update-ref` with the expected old value), then bring the primary checkout along with `git read-tree -m -u`. If main moved meanwhile, nothing lands and the candidate is validated again. Each merge is a recorded operation that a restart picks up where it stopped.

If the rebase conflicts or the checks fail, the same session resumes with the output and fixes it, up to `gate.max_fix_attempts` times. After that the task goes to `error`, and its worktree is kept so you can diagnose it. Every merge can be rolled back from the GUI to its `workgang/pre-<task>` tag.

Optionally, a read-only reviewer session reads the change first, and with `git.land = "pr"` the last step opens a pull request instead of fast-forwarding main. See [Reviewer and pull requests](review-and-pull-requests.md).

### Four kinds of evidence

"Done" means landed, and landing can need four independent verdicts, which Workgang records and shows separately: the **task gate** (the steps above, on the task's own commit), the optional **integration gate** (`gate.integration_commands` on a candidate made of main plus the task, and possibly other queued tasks, checked before main moves), the optional **reviewer** (a read-only agent reading the diff), and **human acceptance** (a person's verdict on the task's `human` acceptance checks). Passing one never stands in for another: a task can pass its own gate and fail integration because of a change it meets on main. The board shows one badge per verdict that applies, and the task page an Evidence panel with the commit each one checked, its logs and any failed integration candidates (kept branch, logs, and the command to inspect it). See [Four kinds of evidence](review-and-pull-requests.md#four-kinds-of-evidence).

### Rollback

**Roll back** a task (**Settings → Roll back main** in the GUI, `POST /api/rollback` with `{"task_id": ...}`, or the orchestrate skill) to move main back to the commit it had just before that task landed: the task's `workgang/pre-<task>` tag. That task and every task that landed after it are reopened as `ready` (their dependants wait on them again), their rollback tags are deleted, and their commits are marked `rolled_back` in the ledger.

What rollback guarantees:

- **Main ends at exactly the rollback point**, moved by a compare-and-swap on `refs/heads/main` from the main it read at the start. If main changes in between, nothing moves.
- **Your uncommitted edits are kept.** The primary checkout is brought back with `git read-tree -m -u`, not `git reset --hard`. If you have uncommitted changes (staged, unstaged or untracked) to a file the rollback would change, nothing moves: the rollback is refused with the list of files, so you can commit or stash them and try again. Edits to other files stay as they are.
- **It is recorded.** Each rollback is a merge operation of kind `rollback` (`M<n>`): the target, the main it started from and the tasks to reopen are written before main moves. When it finishes, a `rollback` event on the task carries both SHAs (`from_sha`, the old main, and `to_sha`, the rollback point), the reopened tasks and the commits that left main. git's reflog for main has a `workgang: roll back <task> (M<n>)` entry.
- **It survives a crash.** On restart, an unfinished rollback is checked against the repository: if main is already at the rollback point, the rest of the bookkeeping runs once; if main is still where the rollback started, it is tried again (with the same check of your edits); if main is somewhere else, it stops, changes nothing and tells you in the inbox.

What rollback does not reverse:

- **Everything on main after the rollback point leaves main**, not only the task's own work: later tasks (they are reopened), Workgang's record commits (task outcomes, decisions) and **your own commits** made on main since. The `rollback` event lists them; they stay in git's reflog (for its expiry time, 90 days by default) so you can cherry-pick them back.
- **Anything pushed.** A remote main or task branch that you pushed (or that `git.push_after_merge` pushed) is not touched; pushing main afterwards needs a force push, which is up to you.
- **Pull requests.** With `git.land = "pr"` there is no rollback point, so a task landed by pull request can't be rolled back here: revert it on GitHub. Pull requests already opened or merged stay as they are.
- **External side effects.** Whatever a session or a gate command did outside the repository (package publishes, API calls, database changes, messages, files outside the worktree) stays done.
- **Spend.** Money and usage spent on the rolled-back tasks stay in the ledger and count towards your caps; running the reopened tasks again costs more.
- **Work in flight.** A task that is still running or merging and branched after the rollback point already holds the rolled-back work in its branch; landing it brings that work back. The rollback lists such tasks in its event and as a warning; restart them, or drop those commits from their branch.
- **Sessions.** Reopened tasks start fresh sessions on the new main; their old session, worktree and branch are gone.

## Timeline and event export

Workgang records every status change, merge step and session event in `.workgang/state.db`, append-only. Each record says what changed (previous and new status), who caused it (`user`, `scheduler`, `agent`, `backend`, `git`, `ci` or `system`), why, and the commit it is about, so a task's history can be read back from the record alone.

- **In the GUI**, a task's **Timeline** tab lists its events oldest first. Tick *Include the session transcript* to add assistant text and tool calls. **Export JSON** downloads the redacted export described below.
- **On the command line**, `workgang events --task T5` prints the same timeline (`--all` adds the transcript, `--limit N` keeps the newest N; without `--task`, every task). `workgang events --task T5 --json` prints the export.
- **Over HTTP**, `GET /api/tasks/<id>/timeline` returns `{"task_id", "events": [...]}`; `?all=1` adds the transcript and `?export=1` returns the export.

An export (`"format": "workgang-events"`) holds every event of the task, transcript included, each with `id`, `ts` (RFC 3339, UTC), `type`, `goal_id`, `plan_id`, `task_id`, `session_id`, `run_id`, `prev_state`, `new_state`, `actor`, `reason`, `op_id`, `commit_sha` and `payload`. Order by `id`: timestamps are informational.

**Redaction.** Secrets are redacted when an event is written (best effort: if redaction fails the event is still written, marked `redaction_skipped`) and again on export. A secret is the value of an environment variable whose name contains `KEY`, `TOKEN`, `SECRET`, `PASS`, `PASSWORD`, `CREDENTIAL`, `AUTH`, `COOKIE` or `PRIVATE` (8 characters or more, not a file path), the variables you list under `[redact] env = ["NAME"]`, under `security.env` or in an agent profile's `pass_env`, secret config values such as `server.token`, webhook URLs and agent profiles' `env` values, the value assigned to a secret-looking name (`DATABASE_PASSWORD=...`, `aws_secret_access_key = ...`, `"password": "..."`, also inside a JSON string), and anything that looks like an Anthropic, OpenAI, GitHub, GitLab, AWS, Stripe, npm, PyPI, Slack or Google key, a JWT, a PEM private key, an `Authorization` header, a `Bearer`/`Basic`/`token` credential, a password in a URL or a `token=`/`key=` query value. Each becomes `[redacted:<kind>]`. Acceptance-check and integration evidence (the stored output, the command and the log files) is redacted the same way before it is written. Commit SHAs, ids, status names and file paths are never redacted. An export also replaces prompt bodies (what sessions were told, said and saw: assistant and user text, tool input and output, briefings, pending messages) with `{"redacted": "prompt", "chars": N, "sha256": "<12 hex>"}`; pass `--include-prompts` (or `include_prompts=1`) to keep them, secrets still redacted. The GUI's Activity tab shows prompt bodies: they are your own data on your own machine. Redaction is pattern-based, so check an export before you share it.

## Lean sessions

Every task starts its own session, briefed with only what it needs: `global.md`, your curated `standing.md`, the decision-log entries from its own plan and from the tasks it depends on (newest first, within `context.decisions_chars`), the outcomes of its dependencies, and its spec. Never other sessions' transcripts.

A task keeps its session across questions and reviews. From the second merge-gate fix attempt, or once its context passes `context.handoff_context_tokens`, it hands off instead: the old session writes a summary and the work continues in a fresh one. The task page shows each session's context size.

## Live questions

Claude Code's built-in `AskUserQuestion` and Workgang's own `ask_user` both appear in the GUI as a question deck: one question at a time, tabs by topic, option tiles with descriptions, a preview pane (code, mockups), multi-select, a free-text "something else", keyboard shortcuts (1–9, ← →, Enter), a review step, and "reply in my own words".

In attended mode the session waits for you, still running, for up to `questions.live_wait_min_attended` minutes, and your answer goes straight back into it. If you don't answer in time, the task parks, frees its slot, and resumes with your answers later. Every answer is recorded in the decision log.

## Tools and permissions

Sessions talk to Workgang through an in-process MCP server: `ask_user`, `request_review`, `propose_tasks`, `complete_task`, `report_blocked` and `share_note` (see [Messages, notes and notifications](messages-and-notes.md)).

Every tool call goes through a per-kind **allowlist** (see `config.toml`). Compound shell commands must match the allowlist part by part, and file edits outside the worktree are refused. Anything else becomes a permission request in your inbox. It shows the exact command (or file) and the working directory. You can deny it, or grant it:

- **Once.** A one-time grant covers that exact command in that working directory (or that exact file), and the first call that uses it spends it. The same command later asks again.
- **A pattern, for a scope.** A persistent grant covers a pattern such as `Bash(make test*)` or `Write(docs/*.md)` for this task, its plan, or the whole project (a project grant covers only tasks of the same kind unless the answer sets `"kind": ""`). An `always` answer without a `scope` grants for this task only; ask for `"scope": "plan"` or `"project"` to go wider (the web UI's **Always allow pattern for this kind** button does). It can expire: answer with `expires_in` (`15m`, `1h`, `7d`) or `expires_at`. Patterns that would cover everything, or nearly everything, are refused: `Bash`, `Bash(*)`, a bare write tool, a wildcard tool name, any glob with `[`, `]` or `!` (`Bash([!z]**)`), a Bash pattern that doesn't start with the program it runs (`Bash(*-*)`, `Bash(-*)`, `Bash(a*)`), and a file pattern with no name in it (`Write(*-*)`, `Write(.*)`). The suggested pattern never uses anything the session wrote as a glob: a word with `*`, `?`, `[`, `]` or `!` ends it, and when nothing narrow is left there is no suggestion. A grant's wildcard never stretches over a sub-command separator (`;`, `&&`, `||`, `|`, a lone `&`, a line break) or over a redirection the pattern doesn't spell out, so `Bash(make test*)` doesn't allow `make test > ~/.bashrc`.

Only a person grants: an agent answering through Workgang's MCP `respond` tool can relay a denial, nothing else. Each grant records the requesting task, session and inbox item, the exact action or pattern, the scope, who approved it, when, and its expiry. Grants, their uses (`grant_used`), revocations (`grant_revoked`) and every answer to a permission request (`permission_decision`) appear in the event history. A task's own grants end when it finishes. `GET /api/grants` (`?all=1` includes used, expired and revoked ones, `?task=T3` only those that apply to T3) lists them, and `POST /api/grants/<id>/revoke` revokes one at once. The **Permissions** page in the web UI lists the active grants (what each allows, where it applies, who granted it, its expiry and uses), filters them by task, scope or text, shows the history of used, expired and revoked grants, and revokes a grant after you confirm. From the command line: `workgang grants [--all] [--task T3] [--json]` and `workgang grants revoke 12` (or `--revoke 12`, with optional `--reason`). A revocation takes effect at a running session's next tool call, even when it comes from the command line while `workgang serve` runs. Answers given before this change ("always allow" for a kind, "allow for this task") were moved into grants when the database was upgraded and keep working.

Edits through the Edit, Write, MultiEdit and NotebookEdit tools must stay inside the worktree and the task's [write scope](write-scopes.md). Shell commands containing `$(` or backticks always need your approval.

The allowlist decides which tools and commands run; it doesn't limit what they do. An allowed command runs with your user's rights, so it can read files, reach the network and write outside the worktree. Reads aren't confined to the worktree either. Sessions on other agent CLIs aren't checked call by call at all: they run with whatever permissions their own flags give them, and only the merge gate stands between them and main. See [What a write scope doesn't do](write-scopes.md#what-a-write-scope-doesnt-do) and the threat model in [SECURITY.md](https://github.com/tomrutter/workgang/blob/main/SECURITY.md#threat-model).

## Limits and safety

- **Concurrency:** `max_parallel` sessions, adjustable live in the GUI.
- **Watchdogs:** a task timeout and a stall watchdog.
- **Money:** per-session, per-task, per-mode and daily USD caps. See [Ledger and caps](ledger-and-caps.md).
- **Usage limits:** when a subscription usage limit is hit, scheduling pauses until the reset time.
- **Crash safety:** on restart, merges and rollbacks that were in flight are checked against the repository and carried on from the step they reached; any task left running resumes its Claude session (by session ID) with a note. Orphaned worktrees are pruned.

The design rationale is in [PLAN.md](PLAN.md).
