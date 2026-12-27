# Decision log

Append-only. Workgang adds answers to grilling questions and approved reviews here. Each session is
briefed with the entries from its own plan and from the tasks it depends on (newest first, within a
budget). Decisions that apply everywhere belong in standing.md.

## 2026-12-18 · T2 · Design durable merge operations and the event model

Approved .workgang/reviews/T2.md (PR 10, merged by Tom) with every recommendation: (1) state.db gets its own store.DB_VERSION in user_version, migrated in place on open with a backup first; (2) after a crash in ROLLBACK_POINT_CREATED/LANDING, land without re-running the gate if main == expected_old and branch == validated_sha, otherwise re-validate; (3) tag workgang/pre-<task> just before the CAS, delete it if the op ends without landing; (4) redact secrets on event write (best effort), secrets and prompt bodies on export; (5) add MERGING -> CANCELLED, honoured at step boundaries up to the CAS, too late after; (6) retryable failures retry 3x (30 s, 2 min, 10 min) without using a fix attempt, then error + inbox; 'main moved' re-validates up to 5 times in a row, then asks.

## 2026-12-18 · T13 · Decide the acceptance-check format and waiver policy

Acceptance checks (T13). Checks live in an `acceptance:` front-matter list (id, description, kind,
command, required). The prose "Acceptance criteria" stays as narrative. Kinds: `command`, `human`,
and `review` (advisory only: recorded, never satisfies `required`). Only the merge gate's run
(after rebase, on the candidate SHA) is evidence; sessions may run checks for feedback. A check's version
= sha256 of its normalised definition (description excluded). Evidence keeps the last 20 KB inline, and the full log
(≤1 MB) goes to gitignored `.workgang/evidence/`. Only a human waives, with a mandatory reason, logged to
decisions.md and events. A waiver is bound to (task, check id, version) and survives rebases. New build tasks
need at least one command check after T14; older tasks only warn.

## 2026-12-18 · T25 · Decide how interface contracts are declared

Interface contracts (T25). Declared as `produces:` / `consumes:` repo-path lists in task front matter;
the path is the contract's identity. Produced paths must be inside the producer's write scope, and each
consumed path needs exactly one producer. `consumes:` adds an implicit dependency edge. A contract is
ready when its file is on main; the producer may land it early through the gate (`publish_contract`).
Changing a published contract goes to Tom as an inbox decision; on approval, running consumers are
messaged and finished ones flagged. Consumers record the contract's blob SHA at start. Any file type is
allowed. Validation is an optional `check:` command in T13 format; no built-in OpenAPI/JSON Schema.

## 2026-12-18 · T33 · Decide the security profiles and sandbox technology

Security profiles (T33). Three profiles: trusted-local, restricted, sandboxed. New projects get
`security.profile = "restricted"`; a config without the key means trusted-local, with a start-up warning. Restricted =
today's per-kind allowlists with reads confined to the worktree (+ `security.read_paths`), no web tools,
no project `.claude/settings` permission rules. Env: minimal set (PATH, HOME/USERPROFILE, TEMP/TMP, LANG;
Windows SYSTEMROOT, COMSPEC, PATHEXT, APPDATA, LOCALAPPDATA) + auth var + `security.env`. Network is off at the
tool level only; docs say commands can still reach it. CLI agents need a `restricted_command` that uses their own
sandbox flags. Sandboxed = an OCI container (Docker/rootless Podman) on Linux, macOS and Windows (WSL2
backend). The worktree is mounted, `--network none` by default, and Claude runs through a `cli_path` wrapper. Windows is
required in v1. Review: T37 fresh-context agent review for 0.3; an outside human review before docs call
sandboxed production-ready.

## 2026-12-18 · T49 · Agree the benchmark repos, comparisons and budget

Benchmarks (T49). Repos (forked, pinned SHAs, MIT): python-humanize/humanize,
fastapi/full-stack-fastapi-template, changesets/changesets. Eleven tasks: H1–H3 independent modules, H4 seeded
failing test, H5 human decision (scripted answer after 5 min), F1 API+DB+UI, F2/F3 conflict at
integration, C1–C3 overlapping monorepo scopes. Arms: one Claude Code session, Claude Code native
subagents/worktrees, Workgang max_parallel=1, Workgang max_parallel=3. Current Sonnet pinned, escalation off,
2 repetitions. Budget $400 total, including a $50 pilot that must pass first. Enforced by a dedicated Console workspace
spend limit, plus Workgang caps (unattended max_usd 120 per arm, task $10, session $6, daily $150), auth
= api_key. Results go in docs/benchmarks.md, with raw JSON in benchmarks/results/<date>/.
Spending any of this budget still needs Tom's explicit go-ahead at the time.

## 2026-12-18 · T51 · Design the stable local API and versioning policy

Approved .workgang/reviews/T51.md (PR 10, merged by Tom) with every recommendation: (1) URL prefix /api/v1, with /api/* kept as aliases for the rest of 0.x; (2) the CLI calls a running `workgang serve` over HTTP, else opens a local engine; (3) v1 errors are {"error": {"code", "message", "details"}}, legacy aliases keep the string form; (4) from 0.3 /api/v1 only grows additively, breaking changes need /api/v2 served alongside v1 for at least one minor release; (5) tokenless loopback stays, guarded by Host/Origin/content-type checks (shipped in PR 11); a mandatory per-project token is a later option.

## 2026-12-18 · T33 · Decide the security profiles and sandbox technology

Tom's answers supersede the earlier T33 entry where they differ. Q2: in `restricted`, sessions may read anywhere, but write only inside their worktree. Reads are not confined. Today's per-kind allowlists apply, and project `.claude/settings` permission rules don't count, because Workgang's check runs first (PR 11). Q4 c: the network stays on by default, with no tool-level network block. Q8 c: no sandbox on native Windows in the first version. Q9 b: `sandboxed` ships for Linux and macOS first. On Windows it reports "sandboxed profile unavailable", and `restricted` and `trusted-local` work there as usual. Q1, Q3, Q5, Q6, Q7 and Q10 stay as recommended: restricted is the default for new projects; minimal env plus `security.env`; CLI agents need a `restricted_command`; an OCI container (Docker or rootless Podman) on Linux and macOS; T37 agent review for 0.3, then an outside human review before the docs call `sandboxed` production-ready.

## 2026-12-18 · T49 · Agree the benchmark repos, comparisons and budget

Reopened: Tom asked for more context before deciding. The earlier T49 entry is withdrawn until he answers. T50 must not start.

## 2026-12-18 · T18 · Design the integration-validation stage

Tom approved .workgang/reviews/T18.md with every recommendation. (1) The config keys go in `[gate]`: `integration_commands` (empty means the stage is off, the default), `integration_batch_max` and `integration_timeout_s`. (2) `integration_batch_max = 1` by default. Batching happens only when several tasks finish their own gate during an integration run, and no timer holds a task back. (3) When a multi-task candidate fails, no task is blamed: the batch is split and each task is retried as a single-task candidate in order. A single that fails on a verified main goes back for repair, and Tom gets one notification. `integration_on_batch_failure = "ask"` is opt-in. (4) Failed candidates (`workgang/int/M<n>` plus logs under `.workgang/evidence/integration/`) are kept for 14 days. The 10 most recent failures, and any candidate that still has an unfinished task, are always kept. `workgang integration prune [--all]` cleans up. (5) In PR land mode, integration runs locally before the push, with single-task candidates only, and GitHub CI guards the remote order.

## 2026-12-18 · T38 · Design the agent backend protocol and normalised events

Tom approved .workgang/reviews/T38.md with every recommendation. (1) Events are output only. Anything that needs an answer (permissions, questions, Workgang tool calls) goes through a typed `Host` object that the engine passes in, and the backend awaits it inline. (2) Transcript events keep their type names (`assistant`, `thinking`, `tool_use`, `tool_result`, `mail_delivered`) and gain `v`, `actor = backend` and session/run ids. Lifecycle events are stored as `type = "session"` with `payload.event`. (3) A backend that reports no cost records it as unknown (`cost_usd` NULL, `cost_source = "none"`). Unattended mode refuses to start such a backend while any USD cap is set, giving a scheduling reason. Attended mode warns once. (4) A new `gate.reviewer_agent` setting defaults to the default backend, and config load refuses a backend without the `reviewer` capability. (5) `[claude]` stays as the built-in profile `claude`. `agents.default` replaces `claude.runner`, and `claude.runner = "fake"` keeps working as an alias for the rest of 0.x.

## 2026-12-18 · T49 · Agree the benchmark repos, comparisons and budget

Parked by Tom. No benchmark runs and no spend. T50 stays blocked until Tom reopens T49.

## 2026-12-18 · T65 · Design how Workgang runs in GitHub Actions

Approved .workgang/reviews/T65.md (PR 22, merged by Tom) with every recommendation. GitHub Actions is an optional extra; local runs stay the default and recommended way, and nothing in G2 changes a local run (CI-only behaviour applies only inside a CI job or when the action turns it on; docs keep Actions on its own page). (1) State between runs lives in `actions/cache` under `workgang-state-<run_id>-<attempt>`, restored by prefix, saved with `if: always()`; PR-triggered runs only read. (2) A missing snapshot stops the run unless `fresh: true` / `--fresh`, because a fresh state.db re-runs every done task. (3) Snapshots drop transcripts and prompt bodies, are redacted, carry a manifest (version, DB_VERSION, sha256) and are encrypted with a `WORKGANG_STATE_KEY` secret (openssl aes-256-cbc -pbkdf2 in the action); required on public repos. (4) One issue per inbox item, labelled `workgang`, answered by comment, closed when answered; only admin/maintain/write commenters count; `respond` processes every unprocessed comment. (5) Tokens: GitHub App token recommended, fine-grained PAT the quick way, `GITHUB_TOKEN` allowed with a warning that PR CI needs approving. (6) T67 builds a small snapshot module now (`statesnap.py`); G3's T99 depends on it and reuses it. (7) A composite `action.yml` at this repo's root, used as `tomrutter/workgang@v0.x`; a Marketplace listing (needs a separate repo without workflows) is decided at T73.

## 2026-12-19 · T73 · When the GitHub Action is tried and released

Tom chose to wait for the 0.3 release: no separate release for the action and no trial from main. The action ships with G1's 0.3 release (T62/T63), and T73 (trying it on a real repository, Marketplace decision) now depends on T63.

## 2026-12-19 · T103 · Design phone access: sign-in, LAN exposure, HTTPS and push

Tom approved .workgang/reviews/T103.md with every recommendation. (1) Phones sign in with a pairing link and QR code (single use, 10 minutes, plus a typed 8-character code) exchanged for a session cookie; the header token stays for scripts; passkeys wait for T114. (2) Sessions end after 14 days idle or 30 days in all. (3) Desktop-only, enforced by client address and session kind: terminal take-over, settings changes, raising or resetting caps, rollback of main, grants wider than the request. (4) Plain HTTP on the trusted home WiFi at stage 1; HTTPS only through Tailscale at stage 2. (5) `notify.detail` defaults to `none` on ntfy.sh, `full` elsewhere. (6) ntfy for pushes; no Web Push in G4, no Pushover. (7) A home-screen manifest and icons now, no service worker (dropped from T111 unless T110 shows a need). (8) `segno` for QR codes. Stage 1 was built to these answers in PR 33.

## 2026-12-22 · T37 · Independent security review of profiles, grants and the sandbox

Tom approved .workgang/reviews/T37.md and chose to fix the critical and high findings before 0.3. They became plan P21: T115 (C1), T116 (C2), T117 (H1), T118 (H2), T119 (H3), T120 (H4) and T121 (H5), which T62 now depends on. The medium findings (T122-T126) and the low and info findings (T127) are normal tasks.
