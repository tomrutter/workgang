# Plan for goal G1: acting on the 0.1.0 review

Source: *Workgang: critical review and improvement proposal* (17 December 2026), sections 5.1–5.21,
the roadmap phases A–G (section 6) and the release acceptance tests (section 7).

## How to approve

Nothing in this goal can start until **T1** (an `external` task) is marked received. After merging the
pull request that added this plan, run `workgang serve`, check the board and graph, edit or cancel any
task you disagree with, then mark T1 received in the inbox. Human decisions (`grill` and `review`
tasks) come early in each phase so that build tasks don't start on undecided questions.

## Plans

| Plan | Title | Priority | Review sections | Tasks |
|---|---|---|---|---|
| P1 | Approve the review plan | 100 | — | T1–T1 (1) |
| P2 | Phase A: Reliability foundation | 70 | 5.3, 5.4, 5.14, 5.21 | T2–T12 (11) |
| P3 | Phase B: Verifiable completion | 60 | 5.1, 5.2 | T13–T20 (8) |
| P4 | Phase C: Planning quality | 50 | 5.5–5.8 | T21–T29 (9) |
| P5 | Phase D: Security clarity | 40 | 5.9, 5.10 | T30–T37 (8) |
| P6 | Phase E: Backend abstraction | 30 | 5.11, 5.12 | T38–T42 (5) |
| P7 | Phase F: Operational insight | 20 | 5.15–5.17, 5.19 | T43–T50 (8) |
| P8 | Phase G: Ecosystem and positioning | 10 | 5.13, 5.18, 5.20 | T51–T56 (6) |
| P9 | Release 0.3 acceptance | 5 | §7 | T57–T63 (7) |

## Tasks

| Task | Kind | Title | Depends on | Est. |
|---|---|---|---|---|
| T1 | external | Tom approves the review plan | — | 0.2 |
| T2 | review | Design durable merge operations and the event model | T1 | 1.5 |
| T3 | build | Version the .workgang/ file formats with safe upgrades | T1 | 2 |
| T4 | build | Record a structured event for every status transition | T2 | 1.5 |
| T5 | build | Land on main with a compare-and-swap ref update | T2 | 1 |
| T6 | build | Persist merge operations with intent and observed SHAs | T5, T4 | 2 |
| T7 | build | Reconcile in-flight merge operations on restart | T6 | 1.5 |
| T8 | build | Fault-injection harness and crash tests after every merge transition | T7 | 1.5 |
| T9 | build | Recovery tests: agent, worktree and session failures | T8 | 1.5 |
| T10 | build | Recovery tests: SQLite, auth, rate limits, network and disk | T9 | 2 |
| T11 | build | Test and document rollback guarantees and limits | T6 | 1 |
| T12 | build | Task timeline, JSON export and redaction | T4 | 1.5 |
| T13 | grill | Decide the acceptance-check format and waiver policy | T1 | 0.5 |
| T14 | build | Parse structured acceptance checks in task specs | T13, T3 | 1 |
| T15 | build | Run command checks and store commit-bound evidence | T14, T6 | 1.5 |
| T16 | build | Require evidence before merge; human checks and audited waivers | T15 | 1.5 |
| T17 | build | Show acceptance status in the UI and CLI | T16 | 1 |
| T18 | review | Design the integration-validation stage | T2 | 1 |
| T19 | build | Integration candidates: gate combined changes before landing | T18, T7, T15 | 2.5 |
| T20 | build | Show task gate and integration gate separately | T19, T17 | 1 |
| T21 | build | Lint proposed plans before approval | T14 | 1.5 |
| T22 | build | Independent plan critique session | T21 | 1.5 |
| T23 | build | Accept, edit or reject individual proposed tasks; version approvals | T21 | 1.5 |
| T24 | build | Task sizing and uncertainty metadata | T21 | 1 |
| T25 | grill | Decide how interface contracts are declared | T1 | 0.5 |
| T26 | build | Contract artifacts between dependent tasks | T25, T14 | 2 |
| T27 | build | Show contract ownership and status in the UI | T26 | 0.5 |
| T28 | build | Explain why each task is or is not running | T1 | 1.5 |
| T29 | build | Prefer tasks that unblock the most work; deadlines | T28 | 1 |
| T30 | build | Document write scopes as change governance, not a sandbox | T1 | 0.5 |
| T31 | build | Narrow, expiring, auditable permission grants | T1, T4 | 1.5 |
| T32 | build | Permissions page to list and revoke grants | T31 | 1 |
| T33 | grill | Decide the security profiles and sandbox technology | T1 | 0.5 |
| T34 | build | Restricted security profile, deny by default | T33, T31 | 2 |
| T35 | build | Show each session's effective security profile | T34 | 1 |
| T36 | build | Sandboxed profile: run sessions in a container | T34 | 3 |
| T37 | review | Independent security review of profiles and grants | T34, T31 | 1 |
| T38 | review | Design the agent backend protocol and normalised events | T1, T2 | 1 |
| T39 | build | Agent backend protocol with Claude as reference | T38 | 2.5 |
| T40 | build | Machine-readable backend capability declarations | T39 | 1 |
| T41 | build | No backend branching in the scheduler; second-backend conformance | T40 | 1.5 |
| T42 | build | Show backend capabilities and unavailable features in the UI | T40 | 0.5 |
| T43 | build | Usage records with cost provenance | T39, T4 | 1.5 |
| T44 | build | Label every cost figure by source | T43 | 1 |
| T45 | build | Non-dollar budgets and enforcement when usage is missing | T43 | 1.5 |
| T46 | build | Operational metrics derived from events | T12, T19 | 1.5 |
| T47 | build | Inbox triage: blocked tasks, downstream impact, linked duplicates | T28 | 1.5 |
| T48 | build | Answer once, apply to selected tasks; standing guidance | T47 | 1 |
| T49 | grill | Agree the benchmark repos, comparisons and budget | T1 | 0.5 |
| T50 | build | Benchmark harness and serial vs parallel report | T49, T46 | 2.5 |
| T51 | review | Design the stable local API and versioning policy | T1 | 1 |
| T52 | build | Service layer shared by HTTP API, CLI and MCP | T51, T6, T39 | 2.5 |
| T53 | build | Versioned API schema and reference docs | T52 | 1 |
| T54 | build | Export and automation hooks | T52, T12 | 1 |
| T55 | build | Lead the product message with workflow guarantees | T1 | 0.5 |
| T56 | build | Production-readiness checklist page | T1 | 0.5 |
| T57 | build | Release tests: workflow correctness | T16, T23, T21 | 1 |
| T58 | build | Release tests: git correctness | T8, T11, T19 | 1 |
| T59 | build | Release tests: security | T31, T34, T12, T30 | 1 |
| T60 | build | Release tests: cost and limits | T43, T45 | 0.5 |
| T61 | build | Release tests: backend compatibility | T41 | 0.5 |
| T62 | build | Update readiness checklist, docs and CHANGELOG for 0.3 | T57, T58, T59, T60, T61, T56, T55 | 0.5 |
| T63 | external | Tom signs off the 0.3 release | T62 | 0.2 |

## Dependency graph

```mermaid
flowchart LR
  subgraph P1["Approve the review plan"]
    T1["T1 Tom approves the review plan"]
  end
  subgraph P2["Phase A: Reliability foundation"]
    T2["T2 Design durable merge operations and the event model"]
    T3["T3 Version the .workgang/ file formats with safe upgrades"]
    T4["T4 Record a structured event for every status transition"]
    T5["T5 Land on main with a compare-and-swap ref update"]
    T6["T6 Persist merge operations with intent and observed SHAs"]
    T7["T7 Reconcile in-flight merge operations on restart"]
    T8["T8 Fault-injection harness and crash tests after every merge transition"]
    T9["T9 Recovery tests: agent, worktree and session failures"]
    T10["T10 Recovery tests: SQLite, auth, rate limits, network and disk"]
    T11["T11 Test and document rollback guarantees and limits"]
    T12["T12 Task timeline, JSON export and redaction"]
  end
  subgraph P3["Phase B: Verifiable completion"]
    T13["T13 Decide the acceptance-check format and waiver policy"]
    T14["T14 Parse structured acceptance checks in task specs"]
    T15["T15 Run command checks and store commit-bound evidence"]
    T16["T16 Require evidence before merge; human checks and audited waivers"]
    T17["T17 Show acceptance status in the UI and CLI"]
    T18["T18 Design the integration-validation stage"]
    T19["T19 Integration candidates: gate combined changes before landing"]
    T20["T20 Show task gate and integration gate separately"]
  end
  subgraph P4["Phase C: Planning quality"]
    T21["T21 Lint proposed plans before approval"]
    T22["T22 Independent plan critique session"]
    T23["T23 Accept, edit or reject individual proposed tasks; version approvals"]
    T24["T24 Task sizing and uncertainty metadata"]
    T25["T25 Decide how interface contracts are declared"]
    T26["T26 Contract artifacts between dependent tasks"]
    T27["T27 Show contract ownership and status in the UI"]
    T28["T28 Explain why each task is or is not running"]
    T29["T29 Prefer tasks that unblock the most work; deadlines"]
  end
  subgraph P5["Phase D: Security clarity"]
    T30["T30 Document write scopes as change governance, not a sandbox"]
    T31["T31 Narrow, expiring, auditable permission grants"]
    T32["T32 Permissions page to list and revoke grants"]
    T33["T33 Decide the security profiles and sandbox technology"]
    T34["T34 Restricted security profile, deny by default"]
    T35["T35 Show each session's effective security profile"]
    T36["T36 Sandboxed profile: run sessions in a container"]
    T37["T37 Independent security review of profiles and grants"]
  end
  subgraph P6["Phase E: Backend abstraction"]
    T38["T38 Design the agent backend protocol and normalised events"]
    T39["T39 Agent backend protocol with Claude as reference"]
    T40["T40 Machine-readable backend capability declarations"]
    T41["T41 No backend branching in the scheduler; second-backend conformance"]
    T42["T42 Show backend capabilities and unavailable features in the UI"]
  end
  subgraph P7["Phase F: Operational insight"]
    T43["T43 Usage records with cost provenance"]
    T44["T44 Label every cost figure by source"]
    T45["T45 Non-dollar budgets and enforcement when usage is missing"]
    T46["T46 Operational metrics derived from events"]
    T47["T47 Inbox triage: blocked tasks, downstream impact, linked duplicates"]
    T48["T48 Answer once, apply to selected tasks; standing guidance"]
    T49["T49 Agree the benchmark repos, comparisons and budget"]
    T50["T50 Benchmark harness and serial vs parallel report"]
  end
  subgraph P8["Phase G: Ecosystem and positioning"]
    T51["T51 Design the stable local API and versioning policy"]
    T52["T52 Service layer shared by HTTP API, CLI and MCP"]
    T53["T53 Versioned API schema and reference docs"]
    T54["T54 Export and automation hooks"]
    T55["T55 Lead the product message with workflow guarantees"]
    T56["T56 Production-readiness checklist page"]
  end
  subgraph P9["Release 0.3 acceptance"]
    T57["T57 Release tests: workflow correctness"]
    T58["T58 Release tests: git correctness"]
    T59["T59 Release tests: security"]
    T60["T60 Release tests: cost and limits"]
    T61["T61 Release tests: backend compatibility"]
    T62["T62 Update readiness checklist, docs and CHANGELOG for 0.3"]
    T63["T63 Tom signs off the 0.3 release"]
  end
  T1 --> T2
  T1 --> T3
  T2 --> T4
  T2 --> T5
  T5 --> T6
  T4 --> T6
  T6 --> T7
  T7 --> T8
  T8 --> T9
  T9 --> T10
  T6 --> T11
  T4 --> T12
  T1 --> T13
  T13 --> T14
  T3 --> T14
  T14 --> T15
  T6 --> T15
  T15 --> T16
  T16 --> T17
  T2 --> T18
  T18 --> T19
  T7 --> T19
  T15 --> T19
  T19 --> T20
  T17 --> T20
  T14 --> T21
  T21 --> T22
  T21 --> T23
  T21 --> T24
  T1 --> T25
  T25 --> T26
  T14 --> T26
  T26 --> T27
  T1 --> T28
  T28 --> T29
  T1 --> T30
  T1 --> T31
  T4 --> T31
  T31 --> T32
  T1 --> T33
  T33 --> T34
  T31 --> T34
  T34 --> T35
  T34 --> T36
  T34 --> T37
  T31 --> T37
  T1 --> T38
  T2 --> T38
  T38 --> T39
  T39 --> T40
  T40 --> T41
  T40 --> T42
  T39 --> T43
  T4 --> T43
  T43 --> T44
  T43 --> T45
  T12 --> T46
  T19 --> T46
  T28 --> T47
  T47 --> T48
  T1 --> T49
  T49 --> T50
  T46 --> T50
  T1 --> T51
  T51 --> T52
  T6 --> T52
  T39 --> T52
  T52 --> T53
  T52 --> T54
  T12 --> T54
  T1 --> T55
  T1 --> T56
  T16 --> T57
  T23 --> T57
  T21 --> T57
  T8 --> T58
  T11 --> T58
  T19 --> T58
  T31 --> T59
  T34 --> T59
  T12 --> T59
  T30 --> T59
  T43 --> T60
  T45 --> T60
  T41 --> T61
  T57 --> T62
  T58 --> T62
  T59 --> T62
  T60 --> T62
  T61 --> T62
  T56 --> T62
  T55 --> T62
  T62 --> T63
```

## Notes

- Most Phase A and B build tasks touch `engine.py` (and `tests/test_engine.py`, which CLAUDE.md requires
  for new engine behaviour), so `scope.avoid_overlap` runs them one at a time. Moving the merge gate into
  `src/workgang/merge.py` (T6) lets later merge work and scheduler work overlap less.
- `.workgang/` format versioning (T3) comes before any spec-format change; later format changes add a
  migration. The command is `workgang upgrade`, to avoid clashing with `workgang migrate` (importer).
- The sandbox (T36) is the largest task; it says to split itself with a planning task if it grows.
- Benchmarks (T50) spend real tokens, so their budget is agreed first (T49).
- Release tasks live in `tests/acceptance/`, one file per section-7 category, so they can run in parallel.
- Tom pushes the `v0.3.0` tag (T63); this environment cannot.
