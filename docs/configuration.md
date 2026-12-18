# Configuration

Each project's settings live in `.workgang/config.toml`, created by `workgang init`. Anything you leave out falls back to the defaults in [`src/workgang/config.py`](https://github.com/tomrutter/workgang/blob/main/src/workgang/config.py), which documents every key. Some settings (concurrency, caps, per-session budget) can also be changed live in the GUI.

## Common settings

```toml
[gate]
commands = ["uv run pytest -q", "uv run ruff check ."]   # what every task must pass before it merges
skip_for_docs_only = true                                # docs-only changes skip the commands
max_fix_attempts = 2

[limits]
max_parallel = 3
task_timeout_min = 90
stall_timeout_min = 15
session_budget_usd = 0.0   # 0 = no cap
task_budget_usd = 0.0
daily_budget_usd = 0.0

[claude]
auth = "api_key"           # or "subscription", "endpoint", "local"
model = ""                 # blank = Claude Code default; required for "local"

[questions]
live_wait_min_attended = 10

[permissions.build]
extra = ["Bash(cargo test*)", "Bash(dotnet test*)"]
```

| Section | What it controls |
|---|---|
| `[git]` | Main branch name, worktree location, optional push after each merge, `land = "merge"` or `"pr"` |
| `[gate]` | Merge-gate commands, timeouts, fix attempts, the optional `reviewer`, [`[[gate.scoped]]`](write-scopes.md#per-package-gate-checks) per-package checks, and the optional [integration checks](review-and-pull-requests.md#integration-checks-before-main-moves) (`integration_commands`, `integration_batch_max`, `integration_timeout_s`, `integration_on_batch_failure`, `integration_keep_days`, `integration_keep_failed`) |
| `[plan]` | The optional [plan critique](concepts.md#plan-critique) (`critique`, `critique_agent`, `critique_model`) |
| `[scope]` | Paths every task may write, and whether overlapping scopes may run together |
| `[limits]` | Concurrency, watchdogs and USD caps; `reserve_for_unblockers` keeps a slot for short tasks that unblock others (see [Concepts](concepts.md#modes)) |
| `[caps.attended]`, `[caps.unattended]` | Starting caps per mode; see [Ledger and caps](ledger-and-caps.md) |
| `[claude]` | Authentication, model, path to the `claude` CLI |
| `[permissions.<kind>]` | `extra` patterns appended to a task kind's allowlist |
| `[context]` | Briefing budgets and when sessions hand off to fresh ones |
| `[questions]` | How long a session waits for a live answer before it parks |
| `[models]` | Model and effort per task kind, and the tiers a task climbs after a failed fix; see [Models, effort and other agents](models-and-agents.md) |
| `[agents.<name>]` | Agent profiles a task can run on (other CLIs, or Claude with its own model) |
| `[notify]` | Webhook and desktop notifications; see [Messages, notes and notifications](messages-and-notes.md) |
| `[notes]` | Who gets shared notes, and how much goes in a briefing |
| `[pr]` | Pull-request landing (`git.land = "pr"`); see [Reviewer and pull requests](review-and-pull-requests.md) |
| `[server]` | Host, port and token for `workgang serve`, and `allowed_hosts` (see [The web server](#the-web-server)) |

Run `workgang doctor` after editing: it checks the gate commands, agent CLIs, `gh` for PR mode and notification settings.

### Plan critique

```toml
[plan]
critique = true            # off by default
critique_agent = ""        # "" = gate.reviewer_agent, else the default agent
critique_model = "opus"    # "" = the planner's own model
```

With `critique = true`, every time a planner proposes tasks Workgang starts one more session: a fresh, read-only critic that reads the drafts and lists objections before the review reaches your inbox (see [Concepts](concepts.md#plan-critique)). It costs one extra session per proposal, including each revised proposal after you request changes, and the review appears only once the critic has finished. The critic's spending counts against the planning task's budget and the caps. `critique_agent` must name an agent that can act as a reviewer; Workgang refuses to start otherwise. A cheaper or stronger `critique_model` than the planner's is a common choice.

Permission patterns are `"Tool"` or `"Tool(glob)"`, where the glob matches a Bash command or a file path.

## The web server

```toml
[server]
host = "127.0.0.1"
port = 8765
token = ""                       # set one, or let `workgang serve` generate one off localhost
allowed_hosts = ["mybox.tailnet.ts.net"]
```

The server answers only to host names it knows, so a web page can't reach it through DNS rebinding: `localhost`, any IP address (such as `127.0.0.1` or a Tailscale address), the configured `host`, and the names in `allowed_hosts`. If you open Workgang by another name, such as a Tailscale MagicDNS name, add that name to `allowed_hosts`; otherwise requests get a 403 that says so. `allowed_hosts = ["*"]` turns the check off.

Requests that change something (anything but `GET`) are also refused with a 403 when they come from another web origin (the `Origin` header) or carry a body that isn't `Content-Type: application/json`, so a page you visit can't drive the API, with or without a token. Scripts and `curl` work as long as they send JSON with that content type. `GET /api/settings` hides secrets such as `server.token` and webhook URLs.

## Authentication

| `claude.auth` | Sessions use | Notes |
|---|---|---|
| `api_key` (default) | `ANTHROPIC_API_KEY` | If it's missing, nothing starts and the GUI says why. Workgang never falls back to a claude.ai login on its own. |
| `subscription` | Your own claude.ai login | For your personal use on your own machine only. Make sure `ANTHROPIC_API_KEY` isn't set, or Claude Code bills the key instead. |
| `endpoint` | Any Anthropic-compatible endpoint (LiteLLM, OpenRouter, a company gateway) | Set `base_url` and `api_key_env`, the *name* of the variable that holds the key. The key itself never goes in config.toml. |
| `local` | A local Anthropic-compatible server such as [Ollama](https://docs.ollama.com/api/anthropic-compatibility) (the default `base_url`, `http://localhost:11434`), LM Studio or llama.cpp | Needs `model`. Costs are recorded as $0. |

```toml
[claude]
auth = "endpoint"
base_url = "https://gateway.example.com"   # without /v1
api_key_env = "MY_GATEWAY_KEY"
auth_header = "bearer"                     # or "x-api-key"
```

**About `subscription`.** [Anthropic doesn't allow](https://code.claude.com/docs/en/agent-sdk/overview) tools offered to other people to use claude.ai login without its approval. Keep the API-key default if you share Workgang or run it for others.

**About local models.** Small local models often struggle with tool-heavy agent work. Pick a capable coding model with a large context window (64k or more).

## The Claude Agent SDK pin

Workgang pins `claude-agent-sdk` to an exact version, because the SDK is pre-1.0 and Workgang relies on its details. `tests/test_sdk_contract.py` checks every part of the SDK that Workgang uses. A weekly "SDK canary" CI job runs that test, and the runner tests, against the newest SDK release. When it's green on a new version, bump the pin in `pyproject.toml`. When it's red, the failing assertion names what changed.
