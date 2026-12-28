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
| `[hooks]` | [Automation hooks](#automation-hooks-and-export): selected events as JSON to your own endpoint |
| `[notes]` | Who gets shared notes, and how much goes in a briefing |
| `[pr]` | Pull-request landing (`git.land = "pr"`); see [Reviewer and pull requests](review-and-pull-requests.md) |
| `[server]` | Host, port, `allowed_hosts` and session lifetimes for `workgang serve` (see [The web server](#the-web-server); the token is never set here) |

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

[security.sandbox]              # the sandboxed profile only: see Security profiles
image = "my-agent:1"
memory = "4g"                   # container memory limit; "" for none
cpus = 2                        # container CPU limit, capped at what the runtime has; 0 for none
read_only = true                # read-only root filesystem, with private /tmp and /var/tmp

[security.kinds]                # optional: per task kind
review = "trusted-local"

[security.tasks]                # optional: per task id; wins over the kind and the project
T12 = "trusted-local"
```

The values of the variables in `security.env` (and in an agent profile's `pass_env`) are redacted from events, evidence output and logs whatever their names, as are the values in an agent profile's `env` table. Name only what sessions need.

`workgang init` writes `profile = "restricted"`. A config without `security.profile` runs as `trusted-local` and prints a warning at start-up. An unknown name, here or under `kinds` or `tasks`, stops Workgang at start-up. `sandboxed` runs each session in a container on Linux and macOS when `[security.sandbox] image` is set and Docker or Podman is reachable (see [Security profiles](security-profiles.md)); otherwise, and always on native Windows, asking for it stops Workgang at start-up with "sandboxed profile unavailable".

| | `trusted-local` | `restricted` |
|---|---|---|
| Tools | Your allowlists and grants. Claude Code's own read and coordination tools (`Read`, `Glob`, `Grep`, `Task`...) run without a check. | Every tool call is checked against the allowlist, the read tools included, so a tool that isn't listed is refused (or raises a permission request). Only coordination built-ins that touch nothing outside the session (`TodoWrite`, `ToolSearch`, its own background shells and sub-tasks, plan mode) run without an entry. Permission rules in the repository's `.claude/settings.json` don't count under either profile. |
| Reads | Anywhere your user can read | Anywhere your user can read |
| Writes | File tools only inside the worktree | File tools only inside the worktree. Shell commands that visibly write outside it are refused too: redirections (`> file`, `>> file`, `&> file`, `>& file`, `>| file`, `<> file`), `rm`, `cp`, `mv`, `mkdir`, `tee`, `New-Item` and similar with an outside path, `git -C <outside dir>` for a writing git command, output options such as `--output` and `pytest --basetemp`, and `cd` out of the worktree, also when a launcher such as `uv run` or `sh -c` runs the command (see below). Variables in a target are expanded from the session's own environment (`~`, `$HOME`, `${HOME}`, `$env:USERPROFILE`, `%USERPROFILE%`, `$TMPDIR`...; `$PWD` is the worktree); a variable the session's environment doesn't have (`$X` set earlier on the line, `$1`, `${X:-y}`) counts as outside, and a glob counts by the folder it starts from (`rm -rf ~/*` is refused, `rm *.pyc` isn't). |
| Environment | Workgang's whole environment | Only `PATH`, `HOME`, `USERPROFILE`, `TEMP`, `TMP`, `TMPDIR`, `LANG`, on Windows also `SYSTEMROOT`, `COMSPEC`, `PATHEXT`, `APPDATA`, `LOCALAPPDATA`; the agent's credentials (`ANTHROPIC_API_KEY` in `api_key` mode, `CLAUDE_CODE_OAUTH_TOKEN` and `CLAUDE_CONFIG_DIR` for a claude.ai login; `endpoint` and `local` set their own); and the names in `security.env`. Behind a proxy, list `HTTPS_PROXY`, `NO_PROXY` and any CA bundle variable there. |
| Network | On | On by default. With `network = false`, `WebFetch`, `WebSearch`, MCP servers other than Workgang's, network clients (`curl`, `wget`, `ssh`, `scp`, `Invoke-WebRequest`...) and remote git commands (`clone`, `fetch`, `pull`, `push`) are refused. |
| Other agent CLIs | Run with their own flags | Refused unless the `[agents.<name>]` profile sets `restricted_command` (and `restricted_resume_command` to resume) using the CLI's own limits, for example `["codex", "exec", "--sandbox", "workspace-write", "{prompt}"]`. The CLI gets the restricted environment plus the names in the profile's `pass_env` and the values in its `env` table. |

What the profile refuses, it refuses outright: no permission request, and no grant can lift it.

**Grants stay narrow under every profile** (security finding M1). A grant pattern may glob only with `*` and `?`,
a Bash pattern must start with the program it runs (`Bash(make test*)`, `Bash(CI=1 pytest*)`), and a file pattern
must spell part of a name (`Write(docs/*.md)`, `Write(*.md)`). `Bash([!z]**)`, `Bash(*-*)`, `Bash(a*)`,
`Write([!~]*)` and `Write(.*)` are refused. Answering a permission request with **always** grants for that task
unless you pick a wider scope, and the suggested pattern never carries glob characters from the session's command.
See [Tools and permissions](concepts.md#tools-and-permissions).

### Commands that run other commands

Some allowed tools can run any program or write any file through an option, and some programs only launch another one. Workgang handles both under every profile, and refuses more under `restricted`:

- **Launchers are looked through.** `uv run`, `uvx`, `npx`, `npm exec`, `pnpm dlx`, `pipx run`, `poetry run`, `env`, `xargs`, `find -exec`, `timeout`, `nice`, `sudo`, `sh -c`/`bash -c`, `cmd /c` and `powershell -Command` run another command, and that command must be allowed on its own. An allowlist entry like `Bash(uv run*)` doesn't cover `uv run sh -c '...'` or `uv run curl ...`: its wildcard would stand for the program. `Bash(uv run pytest*)` does cover `uv run pytest -q`, because it names the program. Grants are matched the same way. The default `build` allowlist lists `uv run pytest`, `uv run python -m pytest`, `uv run ruff` and `uv run mypy` instead of all of `uv run`. Under `restricted`, the network, outside-write and `workgang` CLI checks apply to the launched command too.
- **Options that run a command or write anywhere** are never covered by an allowlist wildcard; a pattern has to spell the option out. Under `restricted` they are refused outright: `git rebase --exec`/`-x`, `git log`/`diff`/`show --output`, `--ext-diff`, `--textconv`, `git -c` with any key except a short safe list (`user.name`, `user.email`, `color.*` and similar: `alias.*`, `core.pager`, `core.sshCommand`, `core.hooksPath`, `core.fsmonitor` and `filter.*` can all name a program), `--config-env`, `--exec-path=`, `--upload-pack`, `--receive-pack`, `git grep -O`, `git submodule foreach`, `git bisect run`, `git filter-branch`, `git difftool`, writing `git config` (it lives outside the worktree), `npm --script-shell`/`--prefix`, and environment assignments that make a program run something else (`GIT_PAGER=`, `GIT_SSH_COMMAND=`, `GIT_EXTERNAL_DIFF=`, `LD_PRELOAD=`, `PAGER=`, `NODE_OPTIONS=`...; `GIT_EDITOR=true` is fine). Git's abbreviated long options (`--exe`) count too.
- **Output options are writes.** `--output` (also `--output=<path>`), `curl -o`/`-o<path>`, `wget -O`, `sort -o`, `dd of=`, `--basetemp`, `--junitxml`, `--cache-dir`, `--cov-report=html:<dir>`, `git format-patch -o`, `git worktree add <path>`, `ruff format`/`ruff check --fix`, `black`, `sed -i` and similar are checked like redirections: under `restricted`, an outside path is refused.
- **What can't be seen through is refused** under `restricted`: an encoded PowerShell command, a program named by a variable (`$CMD`), unbalanced quotes, or launchers nested more than four deep.

**What `restricted` doesn't do.** It checks what a tool call says, not what the program it starts does. An allowed test runner runs the repository's code: a session can write a `conftest.py` (or a test, a `package.json` script, a build file) and then run `pytest`, `npm test` or `npm run`, and that code can do anything your user can, including reading your files, writing anywhere and reaching the network, with the restricted environment. The same goes for a build script, or `python -c` if you allow it. The checks above stop a session from slipping an arbitrary command past the allowlist, not from running code it wrote. Only an OS sandbox confines that; that is the `sandboxed` profile (T36). There is no sandbox on native Windows in this version. Agent CLIs other than Claude (`[agents.<name>]`) aren't checked call by call at all; under `restricted` they rely on their own `restricted_command` flags.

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

`security.sandbox.image` (for the coming `sandboxed` profile) must be an image name: it must start with a letter or digit and use only letters, digits and `. _ / : @ + -`. A name that starts with `-` (which a container runtime would read as an option such as `--privileged`), or that has whitespace or control characters, stops Workgang at start-up, and so does a value outside the reference grammar Docker and Podman share (`[registry[:port]/]name[:tag][@digest]`, the name in lower case, a digest of at least 32 hex digits). The name is checked again wherever the image is used, and `--` ends the runtime's options before it. `security.sandbox.read_paths` and `write_paths` can't name your home folder or a folder that holds it, a Unix socket, or a folder that holds a container runtime's socket or lies inside a runtime's own folder (`/run`, `/var/run`, `~/.docker` and the like; symlinks resolved, case ignored): see [Security profiles](security-profiles.md#what-is-enforced).

### Git hooks in task worktrees

Workgang runs git itself in each task worktree: it commits what a session left uncommitted, rebases the branch at the merge gate and updates refs. Git runs hooks for those calls, as your user and with Workgang's whole environment. A relative `core.hooksPath` (husky's `.husky/_` is the common case) is resolved inside whichever checkout git runs in, so in a task worktree it would name hooks the session itself can write.

So every git call Workgang makes passes an absolute `core.hooksPath`, read from your configuration in the primary checkout:

| `core.hooksPath` | Hooks Workgang's git calls run |
|---|---|
| not set | git's default, `.git/hooks` of the repository |
| relative, such as `.husky/_` | that folder in the **primary checkout**, the hooks your own commits on main run |
| absolute, outside the worktree root | that folder |
| inside the worktree root (`git.worktree_root`), or unreadable | none |

With husky, run `npm install` (or `husky`) in the primary checkout so `.husky/_` exists there, and the project's hooks keep running for Workgang's commits. Husky's `.husky/_/h` runs `.husky/<hook>` from the primary checkout, which is main's committed version, with the task worktree as its working directory, so a hook that starts the project's tools (`lint-staged`, `npm test`) runs the branch's code, the same way the merge gate's commands do. Hook edits a session makes reach your commits only once they pass the gate and land on main. A session's own `git commit` in its worktree still runs the worktree's hooks, like any other command it runs.

The value is read again whenever the repository's `.git/config` or your global git config changes; a change to the system config is picked up at the next start.

### Sessions can't act as you through the API

**The control key is the protection.** `workgang serve` makes a fresh **control key** on every start. Requests that change something (anything but `GET`) and the take-over terminal need that key; reading doesn't. The key lives only in the server's memory and in the page you signed in with. It is never written to disk, put in a URL or passed to a session. `server.require_key = false` turns the key off when no token is set, which lets any program on your machine, sessions included, change things through the API.

**A check in front of it, not a boundary.** Under every profile, Workgang also refuses tool calls that look aimed at its API, before the allowlist, so no grant lifts them (T34, widened in T124 for security finding M3):

- the server's port with any host (`localhost:8765`, `http://[::1]:8765`, `0x7f000001:8765`, `host:08765`);
- a loopback host (`localhost` and `*.localhost`, `127.x` in short forms such as `127.1`, `::1`, `0.0.0.0`, `host.docker.internal`) or the server's bind host together with the port as a separate word anywhere in the call (`nc localhost 8765`, `telnet 127.0.0.1 8765`, `--port 8765`, `("127.0.0.1", 8765)`, `P=8765; curl localhost:$P`);
- a loopback host with a port the check can't read (`curl localhost:$P`, `nc 127.0.0.1 $P`, `("localhost", port)`);
- network clients that read where to connect from a file or a config directory: `curl -K`/`--config`, `wget -i`/`-e`/`--config`, `aria2c -i`, and `CURL_HOME=`, `WGETRC=` or `XDG_CONFIG_HOME=` in front of them;
- the same in the arguments of every other tool that could reach the network: `WebFetch`, `WebSearch`, MCP tools other than Workgang's (nested arguments too, so `{"host": "127.0.0.1", "port": 8765}` counts) and tools Workgang doesn't know. File tools, searches and sub-agent prompts aren't read; a sub-agent's own tool calls are checked one by one;
- commands that run the `workgang` CLI.

Under `restricted`, browser-automation MCP tools (a server whose name has `browser`, `playwright`, `puppeteer`, `chrome`, `devtools`, `selenium` and similar in it) may not open a loopback address on any port, because a browser sends your cookies for that host whatever the port. To test a local web app with a browser tool, run that task under `trusted-local` (`[security.tasks]`).

These checks read the text of a tool call. A program can build the address at run time, or read it from a file the check doesn't see, so don't rely on them: the control key is what stops a session from approving its own permission requests or waiving its own checks, and `server.require_key = false` gives that up.

**Signing a browser in.** The link `workgang serve` prints (and opens, with `--open`) carries a single-use **launch code** (`?launch=...`), not the key. The page trades the code for a session cookie and the key, keeps the key in memory and drops the code from the address bar. A copy of the link in your browser history, or in the command line of the browser `--open` started, is worthless once used. Each printed link works once and lasts until it is used or the server stops; a link `--open` makes lasts two minutes. Press **Enter** in the terminal running `workgang serve` for another link, for example for a second browser or after reloading the page. The terminal also prints the key itself, for scripts (`X-Workgang-Token`) and for the CLI (`WORKGANG_CONTROL_KEY`). Don't send `workgang serve`'s output to a file that sessions can read.

**Why a browser's cookie alone only reads.** Restricted sessions may read any file you can, your browser's cookie store and history included. So the cookie a desktop browser gets lets it read but never change anything: every change still needs the key, which the page sends from memory. The cookie also ends with the `workgang serve` run that made it, and after `server.browser_session_hours` (12) at the most. After a reload the page can look but not act until you open a new link. A paired phone's cookie acts on its own, because it lives on the phone (see [Remote access](remote-access.md)).

These are the routes around the key that Workgang closes (security finding H5), and what replaced each:

| Route | Now |
|---|---|
| A desktop browser's session cookie, read from its cookie store | Reads only; ends with the serve run, 12 hours at most |
| The `?token=` URL in browser history or a browser's command line | A single-use launch code; `?token=` on API requests is refused with a message (WebSockets, which can't send headers, still take it) |
| `workgang serve --token ...`, visible in the process list | Refused with a message: use `WORKGANG_TOKEN` or the token file |
| `server.token` in the committed `config.toml`, so every worktree and clone has it | `workgang serve` refuses to start and says where to put it instead |

A program that an allowed command starts runs as your user, so with enough effort it could still change `state.db` directly or read the memory of the browser or the server. Only an OS sandbox closes that: the `sandboxed` profile does for agent CLIs and their gate commands, but Claude sessions can't run sandboxed yet.

**Reading needs no key** unless a server token is set (security finding L1, accepted). Any program on your machine can read the API: tasks, transcripts, the inbox and grants. That is what `state.db` holds, and sessions under `trusted-local` and `restricted` may read that file anyway. A sandboxed session can reach the API only when its network is on and the runtime routes to your machine's loopback (Docker Desktop's `host.docker.internal`). To make every read need the token, the control key or a signed-in browser, set `WORKGANG_TOKEN` or the token file; to keep sandboxed sessions away from it, set `security.network = false`. The docs browser (`/api/docs/file`) serves only the Markdown files it lists, never `.env`, git's files or other files in the repository, and a `.md` link counts by the file it points at.

## Automation hooks and export

`[notify]` tells *you* that something needs you. `[hooks]` is for *programs*: a CI job, a dashboard, a chat bot.
It posts selected events to a URL as JSON, one request per event, in the order they happened.

```toml
[hooks]
webhook_url_env = "WORKGANG_HOOK_URL"   # the env var holding the URL (or webhook_url = "...", which is committed)
events = ["transition", "inbox", "landed"]   # the default; "*" for all of them
statuses = []                    # transitions only into these statuses, e.g. ["done", "error"]; empty = all
tasks = []                       # only these tasks; empty = all
secret_env = "WORKGANG_HOOK_SECRET"   # optional: sign each body with this env var's value
```

| `events` name | Sent when |
|---|---|
| `transition` | A task changes status (`payload.from`, `payload.to`, `reason`, `actor`) |
| `inbox` | An inbox item opens, changes or is answered (`payload.action` is `opened`, `updated` or `answered`) |
| `landed` | A task's work lands on main, or its pull request is merged (`commit_sha`) |
| `pr` | A pull request is opened or changes state |
| `error` | A task fails, or the merge gate fails |
| `rollback` | Main is rolled back |

Unknown names are ignored. Session transcripts are never sent. Each request is a `POST` with this body:

```json
{ "format": "workgang-hook", "api_version": 1, "hook": "transition", "project": "my-repo",
  "event": { "id": 812, "type": "status", "task_id": "T5", "ts": "2026-12-28T10:15:02.114Z", "actor": "git",
             "reason": "merged", "op_id": "M7", "payload": { "from": "merging", "to": "done", "title": "..." } } }
```

and the headers `X-Workgang-Event` (the hook name), `X-Workgang-Delivery` (the event id, so a receiver can drop
repeats) and, with `secret_env`, `X-Workgang-Signature: sha256=<HMAC-SHA256 of the body with the secret>`. The
payload is part of the versioned API ([HTTP API](api.md#compatibility-policy)): fields may be added, not removed.

**Redaction.** Hook bodies follow the same rules as the event log and the export: secrets Workgang knows (the
server token, webhook URLs and keys from the config, credentials from the environment and `redact.env`, and anything
that looks like a key, token or `Authorization` header) are replaced, and prompt bodies (briefings, messages, answers
written to sessions) become a size and a hash. Task titles, questions and reasons are sent as written, so point hooks
at an endpoint you trust.

**Delivery.** A background thread sends the requests, so a slow endpoint never holds Workgang up. A request that
fails or gets a 5xx, 408 or 429 is tried twice more (after 2 and 10 seconds); any other 4xx is not retried. A failure
shows as a warning in the GUI. Hooks fire wherever the change happens: in `workgang serve`, `workgang run`, or a CLI command that acted on the project directly (which waits up to 20 seconds for its deliveries before it exits).

### Export

`workgang export` writes run status, events and evidence as one JSON document, for a report, an audit or another
tool:

```bash
workgang export                    # a summary per task
workgang export --json > run.json  # the whole document
workgang export --out run.json --task T5 --transcripts
```

The document has `format: "workgang-export"`, `api_version`, `workgang_version`, `exported_at`, `status` (the board,
as `GET /api/v1/status` returns it), the open `inbox`, `project_events`, and `tasks`: for each task its spec and
status, `events`, `runs` (sessions, with cost and tokens), `merge_ops` and `evidence` (acceptance check results with
the tail of their output). Secrets and prompt bodies are always redacted, as for hooks; session transcripts are left
out unless you pass `--transcripts`. When `workgang serve` is running the command asks it; otherwise it reads the
project directly. The same document is `GET /api/v1/export` (`?task=T5&transcripts=1`), which needs no control key.
`workgang data export` is the other export: raw tables as separate files, for backups and moving data (see
[Backups and data](backup-and-data.md)).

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
# token: never here (config.toml is committed). See "The server token" below.
allowed_hosts = ["mybox.tailnet.ts.net"]
require_key = true               # changes need this run's control key (see Security profiles)
allowed_clients = []             # beyond localhost: who may connect (CIDRs); empty = private ranges and Tailscale
public_url = ""                  # the address phones use, if it isn't the bind address
session_idle_days = 14           # a paired phone is signed out after this long unused
session_max_days = 30            # and this long after pairing, whatever happens
browser_session_hours = 12       # a desktop browser's (read-only) cookie lasts at most this long, and one serve run
```

**The server token.** Off localhost, `workgang serve` generates an access token for scripts on each start and prints it. To keep one token across restarts, give it to `workgang serve` in one of two ways, never in `config.toml` (it's committed, so every worktree, container and clone would have it) and never on the command line (other programs can read a command line):

- the `WORKGANG_TOKEN` environment variable. `workgang serve` removes it from its own environment before any session starts, so no session inherits it. On Linux, a process running as you can still read the environment `workgang serve` started with (`/proc/<pid>/environ`);
- a token file outside every repository: `%APPDATA%\workgang\server-token` on Windows, `~/Library/Application Support/workgang/server-token` on macOS, `$XDG_CONFIG_HOME/workgang/server-token` (or `~/.config/...`) elsewhere, or the path in `WORKGANG_TOKEN_FILE`. Sessions running as you can read this file, so put the token's hash there rather than the token: a line `sha256:<64 hex digits>`, the SHA-256 of the token. `workgang serve` prints that line for you when the file holds the token itself. Your scripts keep the token.

`workgang serve --token` and a `server.token` in `config.toml` stop `workgang serve` with a message that says this. Scripts send the token, or the control key, in an `X-Workgang-Token` header; the token works for changes too. The page in your browser never gets the token, only the run's control key. The CLI reads `WORKGANG_TOKEN`, or the token file when it holds the token itself.

The server answers only to host names it knows, so a web page can't reach it through DNS rebinding: `localhost`, any IP address (such as `127.0.0.1` or a Tailscale address), the configured `host`, and the names in `allowed_hosts`. If you open Workgang by another name, such as a Tailscale MagicDNS name, add that name to `allowed_hosts`; otherwise requests get a 403 that says so. `allowed_hosts = ["*"]` turns the check off.

Requests that change something (anything but `GET`) are also refused with a 403 when they come from another web origin (the `Origin` header) or carry a body that isn't `Content-Type: application/json`, so a page you visit can't drive the API, with or without a token. Scripts and `curl` work as long as they send JSON with that content type and the control key `workgang serve` printed (or the server token) in an `X-Workgang-Token` header. `GET /api/settings` hides secrets such as `server.token` and webhook URLs.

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
