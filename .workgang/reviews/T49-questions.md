# T49 questions: benchmark repos, comparisons and budget

For Tom. Answer in one line, e.g. "T49: all recommended except Q5 c". Review section 5.19; feeds T50
(harness, with a free dry-run through the fake runner) and uses T46's metrics. Licences and sizes were
not re-checked online from this session (no GitHub access). T50 confirms them when it pins a SHA.

**Q1. Which repositories?**
- a) Three public, small, MIT-licensed repos, each forked and pinned to a commit SHA so nothing is pushed upstream:
  `python-humanize/humanize` (Python library, independent modules), `fastapi/full-stack-fastapi-template`
  (FastAPI + SQLModel + Postgres + React: API+DB+UI), `changesets/changesets` (TypeScript pnpm monorepo whose
  packages share `@changesets/types`: overlapping scopes).
- b) One synthetic repo built for the benchmark. No licence questions, but less credible.
- c) Workgang itself. Real, but it biases the result, and Workgang changes under the benchmark.
- **Recommended: a.** These are real code that is cheap to test, and one repo per scenario family keeps each run's gate fast.

**Q2. Which tasks? (11 in total, each scenario covered)**
- a) humanize: H1–H3 independent features in the `number`, `time` and `filesize` modules. H4 starts from a seeded bug, so the
  first gate fails (deliberately failing tests). H5 needs a human decision (rounding of negative sizes: grill, then build).
  The template: F1 adds a `due_date` to items (model, Alembic migration, API, generated client, React form, tests).
  F2 renames `Item.title` to `name` and F3 adds title search to the API and UI. Each of F2 and F3 passes alone and they conflict at
  integration. changesets: C1–C3 each add an option touching `@changesets/types` plus one other package (overlapping scopes).
- b) Half the size (one task per scenario, 6 tasks). Cheaper, but too few tasks to show parallel speed-up.
- **Recommended: a.** It covers all six scenarios in section 5.19, and H1–H3 and C1–C3 make the parallel-vs-serial comparison mean something.

**Q3. Who answers the human-decision task (H5)?**
- a) A scripted answer, posted through the API after a fixed 5-minute delay. It counts as one intervention.
- b) Tom, live. Realistic, but no two runs are comparable.
- **Recommended: a.** The run is reproducible and still measures time spent waiting for a person.

**Q4. Which comparisons?**
- a) Four: (S1) one Claude Code session doing each repo's tasks in turn, (S2) Claude Code native subagents/worktrees led by one
  session, (W1) Workgang with `max_parallel = 1`, (W3) Workgang with `max_parallel = 3`.
- b) Only W1 against W3. Cheapest, but it shows nothing against the native tools.
- **Recommended: a.** These are exactly the four comparisons the review lists. One model is pinned (current Sonnet) with
  `models.escalate = false` in every arm, so the only difference is orchestration.

**Q5. How many repetitions, and what dollar budget?**
- a) 1 repetition of 3 arms (no S2): about 33 task-runs, a **$150** cap.
- b) 2 repetitions of 4 arms: 88 task-runs at about $3 (small repos, Sonnet), plus about 30% for repair and integration, gives about $350. Cap: **$400**, of which a
  **$50** pilot (one repetition of W1 on humanize) has to look sane before the rest runs.
- c) 3 repetitions of 4 arms, for variance: a **$1,000** cap.
- **Recommended: b.** Two repetitions show whether a difference is noise, and the pilot stops a broken harness from wasting money.

**Q6. How is the budget enforced?**
- a) A dedicated API key in its own Anthropic Console workspace, with a $400 spend limit (this covers S1 and S2, which run outside Workgang). Plus
  Workgang caps per arm: `caps.unattended.max_usd = 120`, `limits.task_budget_usd = 10`,
  `limits.session_budget_usd = 6`, `limits.daily_budget_usd = 150`, and `claude.auth = "api_key"`.
- b) Workgang caps only. They don't limit S1/S2.
- **Recommended: a.** Ledger caps only see Workgang sessions. `api_key` mode records billed costs, while subscription costs are
  estimates (T43/T44 cost provenance).

**Q7. Where are results published?**
- a) `docs/benchmarks.md` (the report, headlined by cost per accepted, integrated change) plus raw per-run JSON in
  `benchmarks/results/<date>/`, committed.
- b) a), plus a README headline and a blog post.
- c) Internal only until 0.3 ships.
- **Recommended: a.** T50 already targets `docs/benchmarks.md`. Raw data makes the claim checkable. Add the README line once a second
  person has reproduced the result.

## Draft decision-log entry

```
Benchmarks (T49). Repos (forked, pinned SHAs, MIT): python-humanize/humanize,
fastapi/full-stack-fastapi-template, changesets/changesets. Eleven tasks: H1–H3 independent modules, H4 seeded
failing test, H5 human decision (scripted answer after 5 min), F1 API+DB+UI, F2/F3 conflict at
integration, C1–C3 overlapping monorepo scopes. Arms: one Claude Code session, Claude Code native
subagents/worktrees, Workgang max_parallel=1, Workgang max_parallel=3. Current Sonnet pinned, escalation off,
2 repetitions. Budget $400 total, including a $50 pilot that must pass first. Enforced by a dedicated Console workspace
spend limit, plus Workgang caps (unattended max_usd 120 per arm, task $10, session $6, daily $150), auth
= api_key. Results go in docs/benchmarks.md, with raw JSON in benchmarks/results/<date>/.
```
