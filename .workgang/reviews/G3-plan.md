# Plan for goal G3: acting on the updated review

Source: *Workgang: updated critical review and roadmap reassessment* (18 December 2026). The review
judges G1 a sound programme and asks for two things on top of it: that the 0.3 release depend on a few
end-to-end scenarios that work reliably, rather than on every G1 task being marked done, and that the
operational gaps G1 leaves open be closed. Tom asked for all of it, with the end-to-end demonstrations
and macOS support first.

## How to approve

Nothing in this goal starts until **T74** (an `external` task) is marked received. After merging the
pull request that added this plan, check the board and graph, edit or cancel any task you disagree
with, then mark T74 received in the inbox.

The same pull request adds T80 (platform matrix), T84–T89 (the scripted demonstrations) and T96 (the
security review) to the dependencies of G1's **T62**, so the 0.3 release waits for them. The live run
(T90) is not a release dependency, because it spends money and needs a person; add it to T62 if you
want 0.3 to wait for it too.

## Plans

| Plan | Title | Priority | Tasks |
|---|---|---|---|
| P11 | Approve the G3 plan | 100 | T74–T74 (1) |
| P12 | macOS and Python version support | 80 | T75–T81 (7) |
| P13 | End-to-end demonstrations | 75 | T82–T90 (9) |
| P14 | Real failure modes and security evidence | 50 | T91–T97 (7) |
| P15 | Backup, restore and data retention | 40 | T98–T101 (4) |

## Tasks

| Task | Kind | Title | Depends on | Est. |
|---|---|---|---|---|
| T74 | external | Tom approves the G3 plan | — | 0.2 |
| T75 | build | Run CI on macOS and on Python 3.11 to the newest release | T74 | 1.5 |
| T76 | build | Make path handling correct on macOS filesystems | T75 | 1.5 |
| T77 | build | Processes, terminal take-over and locking on macOS and Linux | T75 | 1.5 |
| T78 | build | macOS notifications, doctor checks and install guide | T75 | 1.0 |
| T79 | build | Sandboxed profile on macOS | T36, T75 | 1.5 |
| T80 | build | Publish a platform support matrix | T75, T76, T77, T78 | 0.5 |
| T81 | external | Smoke-test Workgang on a real Mac | T80 | 0.3 |
| T82 | review | Design the end-to-end demonstrations | T74 | 1.0 |
| T83 | build | Build the demonstration harness | T82 | 2.0 |
| T84 | build | Demonstration 1: a feature split into independent tasks | T83 | 1.0 |
| T85 | build | Demonstration 2: tasks that share an API contract | T83, T26, T95 | 1.0 |
| T86 | build | Demonstration 3: a deliberately conflicting integration | T83, T19, T94 | 1.0 |
| T87 | build | Demonstration 4: a task that needs human approval | T83, T16 | 1.0 |
| T88 | build | Demonstration 5: a crash during merge and recovery | T83 | 1.5 |
| T89 | build | Demonstration 6: an unattended run under a restrictive profile and budget | T83, T34, T45 | 1.0 |
| T90 | build | Run the demonstrations live and publish the results | T84, T85, T86, T87, T88, T89 | 1.5 |
| T91 | build | Kill real processes and use a real remote in failure tests | T83, T10 | 2.0 |
| T92 | build | Replay recorded provider responses for auth expiry and rate limits | T10 | 1.0 |
| T93 | build | Adversarial security tests for profiles and the sandbox | T34, T36, T37 | 2.0 |
| T94 | build | Integration candidates: deterministic batches and preserved failures | T19 | 1.0 |
| T95 | build | Reopen downstream work when a contract changes | T26 | 1.0 |
| T96 | build | Publish the security review as a release artifact | T93 | 1.0 |
| T97 | build | Make benchmarks reproducible and quality-aware | T50 | 1.5 |
| T98 | review | Design backup, restore and data retention | T74 | 0.5 |
| T99 | build | workgang backup and restore | T98, T10 | 1.5 |
| T100 | build | workgang data inspect, export, purge and reset | T98, T12 | 1.5 |
| T101 | build | Retention settings and automatic pruning | T100 | 0.5 |

## Review sections to tasks

| Review section | Tasks |
|---|---|
| 3.3 Integration validation: deterministic batches, constituent SHAs, kept failures, no automatic blame | T94, T86 |
| 3.4 Contracts must reopen downstream work | T95, T85 |
| 3.5 What a container sandbox must specify and test | T79, T93, T96 |
| 3.7 Metrics that matter; benchmarks against native agent teams | T97 |
| 5.1 Routine backup and restore | T98, T99 |
| 5.2 Data deletion and retention | T98, T100, T101 |
| 5.3 Platform coverage: macOS, Python 3.11 to newest, platform tests, support matrix | T75–T81 |
| 5.4 Real failure modes, not simulated snapshots | T88, T91, T92 |
| 5.5 Security review as a release artifact | T93, T96 |
| 5.6 Reproducible, quality-aware benchmarks | T97 |
| 5.7 Six end-to-end demonstrations; keep the scope disciplined | T82–T90, and the T62 dependency change |
| 7 Make 0.3 depend on end-to-end scenarios | T62 now depends on T80, T84–T89, T96 |

## Notes

- **Order.** macOS CI (T75) and the demonstration design (T82) depend only on T74, so they can start
  at once. The harness (T83), demonstration 1 (independent tasks) and demonstration 5 (crash and
  recovery) need nothing more from G1. Demonstrations 2, 3, 4 and 6 wait on the G1 features they show:
  contracts (T26), integration candidates (T19), human checks (T16, done) and the restricted profile with
  non-dollar budgets (T34, T45).
- **macOS without a Mac.** GitHub's macOS runners give real CI coverage. What they can't do (a browser,
  a notification, a container runtime) is T81 and the human check on T79. If there's no Mac to hand,
  cancel T81 and the matrix says so.
- **Wide scope on purpose.** T75 is the one task with a wide scope (`src/workgang/**`, `tests/**`),
  because macOS and Python 3.11 failures aren't known until CI runs. It should land as a pull request so
  CI results come back to the session, and push path, process and terminal fixes to T76 and T77.
- **Spending.** Only T90 (live demonstrations) and T97 (benchmarks) spend on a model, each within a
  budget Tom approves first (in T82 and T49).
- **Ids.** G2 (running as a GitHub Action, still in review) uses P10 and T64–T73; G3 starts at P11 and
  T74 so the two can merge in either order.
