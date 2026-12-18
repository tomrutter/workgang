# Running in GitHub Actions (optional)

Workgang is meant to run on your own machine: `workgang serve`, the web UI and the headless CLI are the
recommended way to use it, and nothing on this page is needed for that. Running it from GitHub Actions is an
optional extra for when you want scheduled runs with no machine left on. A workflow picks up the plan where the
last run stopped, lands work as pull requests, and posts anything that needs you as an issue.

It runs in [unattended mode](concepts.md) only, with caps that must be set, so it is best for well-planned
work that rarely needs a decision. When a question comes up, the task waits until you answer on GitHub.

## What you need

- A Workgang project committed to the repository (`.workgang/`, from `workgang init`), with gate commands that
  run on a GitHub-hosted runner.
- `git.land = "pr"` in `.workgang/config.toml` (recommended), so each task becomes a pull request. Without
  it, set `git.push_after_merge = true`, or merged work stays on the runner and is lost.
- Repository secrets:
    - `ANTHROPIC_API_KEY`, or the variable your `endpoint` auth names in `claude.api_key_env`. The
      `subscription` login is personal and is refused in CI.
    - `WORKGANG_STATE_KEY`: any long random string. It encrypts the state saved between runs, and is required on
      public repositories.
    - A token that opens pull requests. See [Tokens](#tokens).

## The workflow

Copy [`docs/examples/workgang-workflow.yml`](https://github.com/tomrutter/workgang/blob/main/docs/examples/workgang-workflow.yml)
to `.github/workflows/workgang.yml`. The core of it:

```yaml
- uses: actions/checkout@v7
  with:
    fetch-depth: 0
- uses: tomrutter/workgang@v0.2.0
  env:
    ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
  with:
    state-key: ${{ secrets.WORKGANG_STATE_KEY }}
    max-tasks: 3
    max-usd: 5
    max-minutes: 50
```

It runs on a nightly schedule, on demand (with a `fresh` input for the very first run), when someone comments on
a Workgang issue, and when CI finishes on a `workgang/*` branch. Every open pull request is checked each run,
so reviews and merges are picked up by the next scheduled run. All triggers share one concurrency group, so only
one run holds the state at a time.

Start it the first time from the Actions tab with **fresh** ticked. After that, a run with no saved state stops
with an error instead of starting over, because starting over would run every finished task again.

### Action inputs

| Input | Default | What it does |
|---|---|---|
| `max-tasks`, `max-usd` | 3, 5 | The unattended caps. A run refuses to start without both. |
| `max-minutes` | 50 | The run stops at this deadline. Interrupted tasks carry on next run. Keep it below the job's `timeout-minutes`. |
| `state-key` | | Encrypts the saved state. Required on public repositories. |
| `github-token` | the job's token | For branches, pull requests and issues. |
| `fresh` | false | First run only. |
| `respond` | false | Take answers from issue comments first (the sample sets it for `issue_comment`). |
| `pr` | | Follow up only this pull request (the sample sets it for `workflow_run`). |
| `sync-inbox` | true | Post items that need you as issues. |
| `mode` | unattended | |
| `workgang-version` | the action's release | |

The action's `exit-code` output is 0 when nothing is left, 2 when it is waiting on you or a pull request, and 1
for an error or a reached cap. Only 1 fails the job. Each run writes a summary to the job page.

## Tokens

GitHub doesn't start workflows for events made with the job's own `GITHUB_TOKEN`. For pull requests it creates
the CI runs but holds them until someone with write access presses **Approve workflows to run**. You can choose:

- **A GitHub App token** (recommended). Create a GitHub App with Contents, Pull requests and Issues set to read
  and write, install it on the repository, store `APP_ID` and `APP_PRIVATE_KEY`, and uncomment the
  `actions/create-github-app-token` lines in the sample. Pass the token to both `actions/checkout` and
  the action. CI then runs on Workgang's pull requests as usual.
- **A fine-grained personal access token**, with the same permissions. It's one secret, but it is tied to you
  and it expires.
- **The job's token.** It needs no setup, but CI on Workgang's pull requests waits for your approval.

The job needs `contents: write`, `pull-requests: write`, `issues: write`, `actions: read` (so failed CI logs
reach the task) and `checks: read`. The sample declares exactly these.

## Answering questions on GitHub

When a task needs you, `workgang github sync-inbox` opens an issue for it, labelled `workgang`, with the
options and how to answer. Reply with a comment:

| Item | Answer |
|---|---|
| Question | The option's number or label, or your own words. For several questions, one line each. |
| Review | `/approve`, `/request-changes <what>`, `/reject <why>` |
| Permission | `/allow-once`, `/deny` (standing grants: use the web UI) |
| External task | `/done` |
| Error | `/retry`, `/restart`, `/cancel`, `/reject` |
| Human check | `/pass`, `/fail <why>`, `/waive <reason>` |

A fenced `json` block is taken as the full answer, in the same format as `workgang respond`. Only people with
write access to the repository can answer, and anyone else's comment is ignored with a reply. A malformed answer
gets a reply explaining the format. The issue closes once the item is answered, here or anywhere else. The
comment starts a run (`workgang github respond`, then `workgang run --ci`), so the task carries on straight away.

## State between runs

A runner is a new machine every time, so the action keeps Workgang's runtime state in the Actions cache:

- `workgang state save <dir>` takes a consistent copy of `.workgang/state.db`, leaves out agent transcripts,
  redacts secrets and prompt bodies, and writes a manifest with a checksum. The action encrypts it with
  `state-key` and saves it under a new cache key each run. `workgang state restore <dir>` puts it back,
  and `workgang state check <dir>` validates one.
- Unfinished work on a task branch is committed and pushed to `refs/workgang-wip/<task>`. These are hidden
  refs, not branches, and the next runner fetches them back. Agent sessions can't move between machines, so
  such a task carries on in a fresh session with a full briefing and its branch.
- Only runs on the default branch save state. Caches saved from pull-request refs aren't visible to later runs.
- The cache drops entries unused for 7 days. The nightly schedule keeps the state fresh. If you run less often,
  expect to need `fresh` again, which repeats finished work, or keep your own copy with `workgang state save`.

## Costs and limits

- Every run is capped by `max-tasks` and `max-usd` on top of your `limits.*` budgets, and the
  [ledger](ledger-and-caps.md) records spend as it does locally.
- GitHub-hosted jobs stop after 6 hours. Keep `max-minutes` well below the job's `timeout-minutes`.
- Runner minutes count against your GitHub plan, and a nightly run with nothing to do costs about a minute.

## Checking the set-up

In a workflow, `WORKGANG_CI=1 workgang doctor` adds CI checks to the usual ones: no `subscription` auth,
work that lands somewhere it survives, both caps, a GitHub token and a full-history checkout.

## Running the same thing elsewhere

The action is a wrapper. Any CI system can do the same with `workgang run --ci` (or `WORKGANG_CI=1`), which
adds the refusals, `--max-minutes`, `--fresh`, `--max-tasks`/`--max-usd`, `--pr`, the exit codes and the
work-in-progress refs, together with `workgang state save|restore` around it. Without `--ci`, `workgang run`
behaves exactly as it does on your machine, even inside a CI job.
