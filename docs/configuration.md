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
session_max_minutes = 0    # non-dollar budgets, 0 = no cap: wall-clock minutes,
session_max_turns = 0      # model turns and tokens per session run (also task_max_*
session_max_tokens = 0     # and daily_max_*), plus daily_max_tasks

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
| `[limits]` | Concurrency, watchdogs, USD caps and the [non-dollar budgets](ledger-and-caps.md#non-dollar-budgets) (`session_max_*`, `task_max_*`, `daily_max_*` for `minutes`, `turns` and `tokens`, and `daily_max_tasks`); `reserve_for_unblockers` keeps a slot for short tasks that unblock others (see [Concepts](concepts.md#modes)) |
| `[caps.attended]`, `[caps.unattended]` | Starting caps per mode: `max_tasks`, `max_usd`, `max_minutes`, `max_turns`, `max_tokens`; see [Ledger and caps](ledger-and-caps.md) |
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

## Security profiles

```toml
[security]
profile = "restricted"          # or "trusted-local"
env = ["DATABASE_URL"]          # extra environment variable names restricted sessions get
network = true                  # false: turn the network tools off (restricted only)

[security.kinds]                # optional: per task kind
review = "trusted-local"

[security.tasks]                # optional: per task id; wins over the kind and the project
T12 = "trusted-local"
```

`workgang init` writes `profile = "restricted"`. A config without `security.profile` runs as `trusted-local` and prints a warning at start-up. An unknown name, here or under `kinds` or `tasks`, stops Workgang at start-up. `sandboxed` runs each session in a container on Linux and macOS when `[security.sandbox] image` is set and Docker or Podman is reachable (see [Security profiles](security-profiles.md)); otherwise, and always on native Windows, asking for it stops Workgang at start-up with "sandboxed profile unavailable".

| | `trusted-local` | `restricted` |
|---|---|---|
| Tools | Your allowlists and grants. Claude Code's own read and coordination tools (`Read`, `Glob`, `Grep`, `Task`...) run without a check. | Every tool call is checked against the allowlist, the read tools included, so a tool that isn't listed is refused (or raises a permission request). Only coordination built-ins that touch nothing outside the session (`TodoWrite`, `ToolSearch`, its own background shells and sub-tasks, plan mode) run without an entry. Permission rules in the repository's `.claude/settings.json` don't count under either profile. |
| Reads | Anywhere your user can read | Anywhere your user can read |
| Writes | File tools only inside the worktree | File tools only inside the worktree. Shell commands that visibly write outside it are refused too: redirections (`> file`), `rm`, `cp`, `mv`, `mkdir`, `tee`, `New-Item` and similar with an outside path, `git -C <outside dir>` for a writing git command, and `cd` out of the worktree. |
| Environment | Workgang's whole environment | Only `PATH`, `HOME`, `USERPROFILE`, `TEMP`, `TMP`, `TMPDIR`, `LANG`, on Windows also `SYSTEMROOT`, `COMSPEC`, `PATHEXT`, `APPDATA`, `LOCALAPPDATA`; the agent's credentials (`ANTHROPIC_API_KEY` in `api_key` mode, `CLAUDE_CODE_OAUTH_TOKEN` and `CLAUDE_CONFIG_DIR` for a claude.ai login; `endpoint` and `local` set their own); and the names in `security.env`. Behind a proxy, list `HTTPS_PROXY`, `NO_PROXY` and any CA bundle variable there. |
| Network | On | On by default. With `network = false`, `WebFetch`, `WebSearch`, MCP servers other than Workgang's, network clients (`curl`, `wget`, `ssh`, `scp`, `Invoke-WebRequest`...) and remote git commands (`clone`, `fetch`, `pull`, `push`) are refused. |
| Other agent CLIs | Run with their own flags | Refused unless the `[agents.<name>]` profile sets `restricted_command` (and `restricted_resume_command` to resume) using the CLI's own limits, for example `["codex", "exec", "--sandbox", "workspace-write", "{prompt}"]`. The CLI gets the restricted environment plus the names in the profile's `pass_env` and the values in its `env` table. |

What the profile refuses, it refuses outright: no permission request, and no grant can lift it.

**What `restricted` doesn't do.** It checks what a tool call says, not what the program it starts does. A test suite, a build script or `python -c` started by an allowed command can still read your files, write anywhere your user can and reach the network, with the restricted environment. Only an OS sandbox enforces those limits; that is the `sandboxed` profile (T36). There is no sandbox on native Windows in this version.

The write-scope check is a separate policy and applies under every profile: at merge time, the branch's diff must stay inside the task's write scope.

### Changes to control files need your approval

Some files change what later sessions, the merge gate or git may do once they reach main. A session could otherwise widen its own powers through them: a `SessionStart` hook in `.claude/settings.json` runs in every later session (and in your own Claude Code), and `.workgang/config.toml` sets the profile, the allowlists, `server.require_key` and the sandbox image. These are the **control files** (the list is `scopes.CONTROL_FILES`; case never counts):

| Path | Why |
|---|---|
| `.claude/` (at any depth) | Claude Code settings: hooks, `env`, `apiKeyHelper`, MCP switches; commands and agents |
| `.mcp.json` | MCP servers that Claude Code starts as processes |
| `.workgang/`, except `.workgang/reviews/` | `config.toml`, and the context, plans and goals every briefing is built from |
| `.gitattributes` (at any depth), `.gitmodules`, `.githooks/`, `.husky/` | git filters and merge drivers, submodule URLs, shared hooks |
| `.github/workflows/` | CI that runs with the repository's secrets |

When a task's branch changes any of them, the merge gate runs as usual and then waits. The task stays `merging`, and the inbox gets an **Approve changes to control files** item that lists the files and shows their diff. **Approve and land** lands the candidate you looked at. **Refuse** sends the task back to its session for a fix, with your note. There is nothing to waive, and only a person can answer: an agent relaying through MCP is refused, and a session can't reach the API. The approval covers exactly the content you saw. If the session changes those files again, or touches another control file, you are asked again. Your answer is recorded as evidence and as a `control_files` event in the task's history.

A change that touches a control file is never treated as docs-only, so `gate.skip_for_docs_only` doesn't skip the gate commands for it, even though `.workgang/` changes otherwise count as documentation. `.workgang/reviews/` is left out because review, plan and grill sessions write their documents there.

`security.sandbox.image` (for the coming `sandboxed` profile) must be an image name: it must start with a letter or digit and use only letters, digits and `. _ / : @ + -`. A name that starts with `-` (which a container runtime would read as an option such as `--privileged`), or that has whitespace or control characters, stops Workgang at start-up. The name is checked again wherever the image is used.

### Sessions can't act as you through the API

Under every profile, a session's shell commands and `WebFetch` calls that name Workgang's port (`127.0.0.1:8765`, `localhost:8765`, `("127.0.0.1", 8765)`, any `host:8765`), and commands that run the `workgang` CLI, are refused, so a session can't approve its own permission requests or waive its own checks with `curl`. The server backs this up: `workgang serve` makes a fresh **control key** on every start and puts it in the URL it prints and opens (`?token=...`). Requests that change something (anything but `GET`) and the take-over terminal need that key; reading doesn't. The key lives only in the server's memory and that URL. It is never written to disk or passed to a session. A page you opened without the key can look but not act: open the printed URL again. With `server.token` set, the token guards everything instead. `server.require_key = false` turns the key off, which lets any program on your machine, sessions included, change things through the API.

A program that an allowed command starts runs as your user, so with enough effort it could still find the key (for example in your browser's history) or change `state.db` directly. Only the `sandboxed` profile will close that.

## Retention and automatic backups

```toml
[retention]              # days; 0 = keep forever (finished tasks only)
transcripts_days = 30
prompts_days = 90
events_days = 0
evidence_days = 90
uploads_days = 90

[backup]
auto = "daily"           # a backup at `run`/`serve` start when none is a day old; "off" to stop
keep = 10                # rotation keeps the newest 10 automatic backups
keep_days = 7            # and any from the last 7 days
```

Pruning runs once a day at `run` or `serve` start, and `workgang data prune` runs it on demand. Committed plans and tasks are never pruned. See [Your data](backup-and-data.md#backups-and-retention).

## The web server

```toml
[server]
host = "127.0.0.1"
port = 8765
token = ""                       # set one, or let `workgang serve` generate one off localhost
allowed_hosts = ["mybox.tailnet.ts.net"]
require_key = true               # changes need this run's control key (see Security profiles)
allowed_clients = []             # beyond localhost: who may connect (CIDRs); empty = private ranges and Tailscale
public_url = ""                  # the address phones use, if it isn't the bind address
session_idle_days = 14           # a paired phone is signed out after this long unused
session_max_days = 30            # and this long after pairing, whatever happens
```

The server answers only to host names it knows, so a web page can't reach it through DNS rebinding: `localhost`, any IP address (such as `127.0.0.1` or a Tailscale address), the configured `host`, and the names in `allowed_hosts`. If you open Workgang by another name, such as a Tailscale MagicDNS name, add that name to `allowed_hosts`; otherwise requests get a 403 that says so. `allowed_hosts = ["*"]` turns the check off.

Requests that change something (anything but `GET`) are also refused with a 403 when they come from another web origin (the `Origin` header) or carry a body that isn't `Content-Type: application/json`, so a page you visit can't drive the API, with or without a token. Scripts and `curl` work as long as they send JSON with that content type and the control key (`X-Workgang-Token` header) from the URL `workgang serve` printed. `GET /api/settings` hides secrets such as `server.token` and webhook URLs.

When Workgang listens on anything but localhost, it also checks the client's address: only loopback, private
ranges (192.168.x.x, 10.x.x.x, 172.16–31.x.x, link-local, IPv6 `fc00::/7`) and Tailscale's addresses may
connect, or only the ranges in `allowed_clients` when you set it. Phones sign in by pairing; see
[Remote access](remote-access.md).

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
