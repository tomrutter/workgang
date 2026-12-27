"""Project configuration: .workgang/config.toml merged over defaults."""
from __future__ import annotations

import copy
import tomllib
from pathlib import Path
from typing import Any

# Permission patterns: "Tool" or "Tool(glob)" where glob matches a Bash command or a file path.
# File tools (Edit/Write/MultiEdit/NotebookEdit) are additionally confined to the task's worktree.
_READ_ONLY = ["Read", "Glob", "Grep", "LS", "TodoWrite", "Task", "mcp__workgang__*"]
_GIT_READ = ["Bash(git status*)", "Bash(git diff*)", "Bash(git log*)", "Bash(git show*)", "Bash(ls*)",
             "Bash(dir*)", "Bash(cat *)", "Bash(type *)", "Bash(pwd*)"]
_GIT_WRITE = ["Bash(git add*)", "Bash(git commit*)", "Bash(git rebase*)", "Bash(git checkout -- *)",
              "Bash(git restore*)", "Bash(git mv*)", "Bash(git rm*)"]
_DOC_WRITE = ["Write(.workgang/*)", "Edit(.workgang/*)", "Write(*.md)", "Edit(*.md)"]

DEFAULTS: dict[str, Any] = {
    "git": {
        "main_branch": "main",
        "worktree_root": "",          # default: ~/.workgang/worktrees/<repo name>
        "push_after_merge": False,
        "remote": "origin",
        # "merge": the merge gate fast-forwards main locally. "pr": after the gate passes, push the task's
        # branch and open a pull request (needs the GitHub CLI, gh); see [pr].
        "land": "merge",
    },
    "gate": {
        "commands": ["pytest -q"],
        "skip_for_docs_only": True,    # only .md / .workgang changes -> no gate commands (never for control files)
        "timeout_s": 1800,
        "max_fix_attempts": 2,
        # A read-only reviewer session checks the diff before the gate; "changes" sends the task back
        # (counts as a fix attempt). reviewer_model: "" = the task's own model.
        "reviewer": False,
        "reviewer_kinds": ["build"],
        "reviewer_model": "",
        # Monorepos: extra commands for the parts of the repo a task changed, e.g.
        # [{"name": "api", "paths": ["packages/api/**"], "commands": ["uv run --directory packages/api pytest -q"]}]
        "scoped": [],
        # Integration candidates (T19): project-level checks on the exact commit that will become main, run in
        # a separate worktree after a task's own gate passed. Empty = the stage is off (the default).
        "integration_commands": [],
        "integration_batch_max": 1,            # >1: tasks that queue during a run share the next candidate
        "integration_timeout_s": 3600,
        "integration_on_batch_failure": "split",   # or "ask": hold the batch and ask in the inbox
        "integration_keep_days": 14,           # failed candidates (branch + logs) older than this are pruned...
        "integration_keep_failed": 10,         # ...but the newest N failures are always kept
    },
    # Plan critique (T22): after a planner proposes tasks, a fresh read-only session with a critic's briefing looks
    # for gaps (migration, tests, interfaces, shared files, task size, assumptions). Its objections go on the plan
    # review next to the lint findings; it never edits, approves or rejects the plan. Off by default: it costs one
    # extra session per proposal. critique_agent: "" = gate.reviewer_agent, else the default agent; it needs the
    # reviewer capability. critique_model: "" = the planner's own model.
    "plan": {
        "critique": False,
        "critique_agent": "",
        "critique_model": "",
    },
    # Resettable caps per mode, counted from the last reset: distinct tasks run, USD spent, and (T45) wall-clock
    # minutes, model turns and tokens used by sessions. 0 = no cap. Adjustable (and resettable) live in the GUI's
    # Ledger page (tasks and USD; the others here or through the API).
    "caps": {
        "attended": {"max_tasks": 0, "max_usd": 0.0, "max_minutes": 0.0, "max_turns": 0, "max_tokens": 0},
        "unattended": {"max_tasks": 0, "max_usd": 0.0, "max_minutes": 0.0, "max_turns": 0, "max_tokens": 0},
    },
    "ledger": {"area_roots": ["packages", "apps", "libs", "services", "modules", "projects"]},
    "scope": {
        "always": [".workgang/reviews/**"],   # writable whatever a task's scope says
        "avoid_overlap": True,               # don't run two tasks with overlapping write scopes at once
    },
    "limits": {
        "max_parallel": 2,
        "task_timeout_min": 90,
        "stall_timeout_min": 15,
        "task_budget_usd": 0.0,        # 0 = no cap: total across all of a task's sessions
        "session_budget_usd": 0.0,     # 0 = no cap: one Claude session run (a start or a resume)
        "daily_budget_usd": 0.0,
        # T45: non-dollar budgets, 0 = no cap. Session caps stop one run (it waits in the inbox to be resumed with a
        # fresh allowance); task caps count all of a task's runs; daily caps count the calendar day (local time).
        # Minutes are wall-clock time and may be fractional. Turns are model turns: the agent's own count, and at least
        # one per tool call it makes. Tokens are every token the model processed (cached ones included), where the
        # agent reports them. See docs/ledger-and-caps.md.
        "session_max_minutes": 0.0,
        "session_max_turns": 0,
        "session_max_tokens": 0,
        "task_max_minutes": 0.0,
        "task_max_turns": 0,
        "task_max_tokens": 0,
        "daily_max_tasks": 0,          # distinct tasks that may run per day (ones already run today may resume)
        "daily_max_minutes": 0.0,
        "daily_max_turns": 0,
        "daily_max_tokens": 0,
        "usage_limit_backoff_min": 30,  # subscription: wait when a usage limit is hit and reset time unknown
        "reserve_for_unblockers": 0,   # slots kept for short tasks that unblock others (true = 1)
    },
    "claude": {
        # "api_key" (default): sessions use ANTHROPIC_API_KEY and won't start without it.
        # "subscription": your own claude.ai login. Only for your personal use on your own machine:
        # Anthropic doesn't allow tools offered to others to use claude.ai login without approval.
        # "endpoint": an Anthropic-compatible endpoint at base_url, key from the env var named by api_key_env.
        # "local": a local Anthropic-compatible server (default Ollama at localhost:11434); model required.
        "auth": "api_key",
        "base_url": "",                # endpoint / local; without /v1
        "api_key_env": "",             # name of the environment variable holding the key, never the key
        "auth_header": "bearer",       # "bearer" (Authorization header) | "x-api-key"
        "model": "",
        "cli_path": "",
        "runner": "claude",            # "claude" | "fake" (tests / demos)
    },
    "permissions": {
        "build": {"allow": [*_READ_ONLY, *_GIT_READ, *_GIT_WRITE, "Edit", "Write", "MultiEdit",
                            "NotebookEdit", "Bash(pytest*)", "Bash(python -m pytest*)",
                            # not "uv run*": that would allow `uv run sh -c ...` (T116)
                            "Bash(uv run pytest*)", "Bash(uv run python -m pytest*)", "Bash(uv run ruff*)",
                            "Bash(uv run mypy*)", "Bash(ruff*)", "Bash(mypy*)", "Bash(npm test*)", "Bash(npm run*)",
                            "Bash(mkdir*)"]},
        "plan": {"allow": [*_READ_ONLY, *_GIT_READ, *_DOC_WRITE, "Bash(git add*)", "Bash(git commit*)"]},
        "review": {"allow": [*_READ_ONLY, *_GIT_READ, *_DOC_WRITE, "Bash(git add*)", "Bash(git commit*)"]},
        "grill": {"allow": [*_READ_ONLY, *_GIT_READ, *_DOC_WRITE, "Bash(git add*)", "Bash(git commit*)"]},
        "external": {"allow": []},
        "reviewer": {"allow": [*_READ_ONLY, *_GIT_READ]},
    },
    "models": {
        # Default model and effort per task kind, e.g. kinds = {plan = "opus", grill = "haiku"}.
        # A task's own model/effort wins; claude.model is the fallback.
        "kinds": {},
        "efforts": {},
        # Escalation: once a fix attempt has failed, retry one tier up (cheapest first).
        "tiers": ["haiku", "sonnet", "opus"],
        "escalate": True,
        "escalate_after_fix_attempts": 1,
        "assume": "sonnet",       # tier assumed for a session with no model set ("" = never escalate those)
    },
    "notify": {
        # Called whenever something lands in the inbox. webhook_url (or the env var named by
        # webhook_url_env) gets a POST; format: "json" | "slack" | "discord" | "ntfy".
        "webhook_url": "",
        "webhook_url_env": "",
        "format": "json",
        "desktop": False,          # Windows toast / macOS notification / notify-send
        "on": ["question", "review", "permission", "external", "error", "pr"],
        "base_url": "",            # e.g. http://192.168.1.20:8765: notifications link to the exact inbox item
        "detail": "auto",          # full | title | none | auto (none for ntfy.sh, full otherwise)
        "ntfy_token_env": "",      # env var holding an ntfy access token (private topics, self-hosted servers)
    },
    "notes": {
        "chars": 6000,             # budget for shared notes from the same plan in a briefing
        "deliver": "plan",         # running sessions that get a note now: "plan" (same plan) | "all" | "none"
    },
    # Named agent profiles a task can pick with `agent:`. type = "claude" (the Agent SDK, optionally with
    # its own model/effort) or "cli" (any coding-agent CLI run as a subprocess; see README).
    "agents": {},
    "pr": {
        "poll_s": 60,              # how often open pull requests are checked
        "ci_retries": 2,           # failing checks go back to the session this many times, then to the inbox
        "review_comments": "agent",   # "agent": change requests and comments go to the session; "inbox": to you
        "draft": False,
        "delete_branch": True,     # delete the remote branch once the PR is merged
    },
    "context": {
        "decisions_chars": 12000,          # budget for decision-log entries in a session's briefing
        "standing_chars": 8000,            # budget for .workgang/context/standing.md
        "handoff_after_fix_attempts": 2,   # from this fix attempt on, continue in a fresh session
        "handoff_context_tokens": 120000,  # resume in a fresh session once a session's context is this big
    },
    "questions": {
        # How long a session waits, still running, for you to answer a question live before it
        # parks (frees its slot) and resumes later with your answers.
        "live_wait_min_attended": 10,
        "live_wait_min_unattended": 0,
    },
    # Security profile (T33/T34; see profiles.py and docs/configuration.md). A config without `profile` means
    # trusted-local, with a start-up warning; `workgang init` writes "restricted". Unknown names fail at start-up.
    "security": {
        "profile": "trusted-local",
        "network": True,          # restricted: false turns WebFetch, WebSearch, other MCP servers, curl... off
        "env": [],                # restricted: extra environment variable names passed to sessions
        "kinds": {},              # per task kind, e.g. {review = "trusted-local"}
        "tasks": {},              # per task id, e.g. {T12 = "trusted-local"}
    },
    # allowed_hosts: extra names the server answers to (the Host header), e.g. a Tailscale MagicDNS name.
    # localhost, loopback and IP addresses are always allowed; "*" turns the check off.
    # require_key: `workgang serve` makes a fresh control key each run and hands it to the page that redeems the
    # single-use link it prints; requests that change something must carry it (sessions never get it). false = any
    # local program may. token: never set here (this file is committed): WORKGANG_TOKEN or the token file (T121).
    # T101 (design T98): finished tasks' runtime data is pruned at `run`/`serve` start and daily, each category at
    # its own age in days (0 = keep forever). Committed plans and tasks are never pruned.
    "retention": {"transcripts_days": 30, "prompts_days": 90, "events_days": 0, "evidence_days": 90,
                  "uploads_days": 90},
    # auto: "daily" = a backup at `run`/`serve` start when none is a day old, or "off". Rotation keeps the newest
    # `keep` automatic backups and any from the last `keep_days` days; other backups are never rotated.
    "backup": {"auto": "daily", "keep": 10, "keep_days": 7},
    "server": {"host": "127.0.0.1", "port": 8765, "token": "", "allowed_hosts": [], "require_key": True,
               # T109: beyond loopback, only these clients (CIDRs) may connect; empty = private ranges + Tailscale
               "allowed_clients": [],
               "public_url": "",            # the address phones use, if not the bind address
               "session_idle_days": 14, "session_max_days": 30,
               "browser_session_hours": 12},  # H5: a desktop browser's read-only cookie, within one serve run
}

DEFAULT_TOML = """# Workgang configuration. Anything omitted falls back to built-in defaults.

schema = 2               # .workgang/ file format version; `workgang upgrade` updates it

[git]
main_branch = "main"
push_after_merge = false
land = "merge"           # or "pr": push the branch and open a pull request once the gate passes (needs gh)

# [pr]
# ci_retries = 2               # failing CI goes back to the session this many times, then to your inbox
# review_comments = "agent"    # or "inbox"

[models]
# Default model / effort per task kind; a task's own `model:` / `effort:` wins.
# kinds = { plan = "opus", grill = "haiku" }
# efforts = { plan = "high" }
tiers = ["haiku", "sonnet", "opus"]   # after a failed fix attempt, retry one tier up
escalate = true

[notify]
# webhook_url_env = "WORKGANG_WEBHOOK"   # env var holding a webhook URL (Slack, Discord, ntfy, anything)
# format = "slack"                       # json | slack | discord | ntfy
desktop = false                          # desktop notification when something needs you

# Agent profiles a task can use with `agent: <name>` in its front matter, e.g.
# [agents.codex]
# type = "cli"
# preset = "codex"

[gate]
# Commands run in the task worktree (after rebasing onto main) before a fast-forward merge.
commands = ["pytest -q"]
skip_for_docs_only = true

# Integration checks: run on main + the task(s) about to land, in a separate worktree, before main moves.
# Empty (the default) = off. See docs/review-and-pull-requests.md.
# integration_commands = ["pytest -q -m slow", "npm run build"]
# integration_batch_max = 1                 # >1: tasks that queue up during a run share the next one
# integration_timeout_s = 3600
# integration_on_batch_failure = "split"    # or "ask"
# integration_keep_days = 14
# integration_keep_failed = 10

# Monorepo: commands that run only when a task changed files under `paths`
# [[gate.scoped]]
# name = "api"
# paths = ["packages/api/**"]
# commands = ["uv run --directory packages/api pytest -q"]

# [plan]
# critique = true          # a read-only critic session reviews each proposed plan (one extra session each time)
# critique_model = "opus"  # "" = the planner's model
# critique_agent = ""      # "" = gate.reviewer_agent, else the default agent

[scope]
# Paths every task may write, whatever its write scope
always = [".workgang/reviews/**"]
# Don't run two tasks at once whose write scopes overlap
avoid_overlap = true

[limits]
max_parallel = 2
session_budget_usd = 0.0 # cap per Claude session run, 0 = none
task_budget_usd = 0.0    # cap per task across its sessions, 0 = none
daily_budget_usd = 0.0   # cap per calendar day, 0 = none
# Non-dollar budgets (0 = none): wall-clock minutes, model turns and tokens per session run, per task and per day
# session_max_minutes = 0
# session_max_turns = 0
# session_max_tokens = 0
# task_max_minutes = 0
# task_max_turns = 0
# task_max_tokens = 0
# daily_max_tasks = 0
# daily_max_minutes = 0
# daily_max_turns = 0
# daily_max_tokens = 0

# Starting caps per mode, counted from the last reset (the GUI's Ledger page can change and reset them)
[caps.unattended]
max_tasks = 0            # distinct tasks; 0 = none
max_usd = 0.0
# max_minutes = 0        # wall-clock minutes of sessions
# max_turns = 0          # model turns
# max_tokens = 0         # tokens, where the agent reports them

[claude]
# "api_key": sessions use ANTHROPIC_API_KEY (and won't start without it).
# "subscription": your own claude.ai login, for your personal use only. Anthropic doesn't allow tools
# offered to other people to use claude.ai login without its approval.
# "endpoint": any Anthropic-compatible endpoint (LiteLLM, OpenRouter, a company gateway):
#   base_url = "https://gateway.example.com"   # without /v1
#   api_key_env = "MY_GATEWAY_KEY"             # the variable's name; the key itself stays out of this file
#   auth_header = "bearer"                     # or "x-api-key"
# "local": a local Anthropic-compatible server such as Ollama (the default base_url, http://localhost:11434),
#   LM Studio or llama.cpp. Needs model, e.g. model = "qwen3-coder". Costs are recorded as $0.
auth = "api_key"
model = ""

[context]
decisions_chars = 12000           # decision-log budget per briefing (newest relevant entries win)
handoff_after_fix_attempts = 2    # this fix attempt and later ones start a fresh session from a handoff summary
handoff_context_tokens = 120000   # hand off to a fresh session once a session's context grows past this

[questions]
live_wait_min_attended = 10       # minutes a session waits for a live answer before parking
live_wait_min_unattended = 0

[security]
# "restricted": every tool call is checked against the allowlists below, sessions write only inside their
# worktree and get a minimal environment. "trusted-local": sessions run as you, with your whole environment.
profile = "restricted"
# env = ["DATABASE_URL"]        # extra environment variable names restricted sessions get
# network = false               # turn off WebFetch, WebSearch, other MCP servers, curl/wget and remote git
# kinds = { review = "trusted-local" }   # per task kind; [security.tasks] per task id

# Extra permissions per task kind are appended to the defaults, e.g.
# [permissions.build]
# extra = ["Bash(cargo test*)"]
"""


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


REDACTED = "***"
_SECRET_KEYS = {"token", "webhook_url", "password", "secret", "api_key", "apikey", "auth_token"}
_SECRET_SUFFIXES = ("_token", "_secret", "_password", "_api_key")


def _secret_key(key: str) -> bool:
    k = key.lower()
    return k in _SECRET_KEYS or k.endswith(_SECRET_SUFFIXES)


def _redact_url(value: str) -> str:
    """Hide the password in a URL's userinfo (https://user:pass@host)."""
    if "://" not in value or "@" not in value:
        return value
    scheme, rest = value.split("://", 1)
    netloc, sep, tail = rest.partition("/")
    if "@" not in netloc:
        return value
    return f"{scheme}://{REDACTED}@{netloc.rsplit('@', 1)[1]}{sep}{tail}"


def redact(data: Any, _key: str = "") -> Any:
    """A copy of config data that is safe to show: secret values (the server token, webhook URLs,
    keys, values of `env` tables) become "***", and passwords in URLs are hidden. Names of
    environment variables (`*_env`) are kept: they aren't secrets."""
    if isinstance(data, dict):
        out: dict[str, Any] = {}
        for k, v in data.items():
            ks = str(k)
            if ks.lower() == "env" and isinstance(v, dict):
                out[k] = {ek: (REDACTED if ev not in ("", None) else ev) for ek, ev in v.items()}
            elif _secret_key(ks) and not isinstance(v, (dict, list)):
                out[k] = REDACTED if v not in ("", None) else v
            else:
                out[k] = redact(v, ks)
        return out
    if isinstance(data, list):
        return [redact(v, _key) for v in data]
    if isinstance(data, str):
        return _redact_url(data)
    return data


class Config:
    def __init__(self, data: dict[str, Any], path: Path | None = None):
        self.data = data
        self.path = path
        self.warnings: list[str] = []     # start-up warnings found while loading

    @classmethod
    def load(cls, repo: Path) -> "Config":
        path = repo / ".workgang" / "config.toml"
        user: dict[str, Any] = {}
        if path.exists():
            user = tomllib.loads(path.read_text(encoding="utf-8"))
        data = _merge(DEFAULTS, user)
        from . import profiles
        warnings = profiles.validate(data, user)    # unknown security profiles fail here, at start-up
        # "extra" permissions are appended rather than replacing the defaults
        for kind, perms in data.get("permissions", {}).items():
            extra = perms.pop("extra", [])
            perms.setdefault("allow", [])
            perms["allow"] = [*perms["allow"], *extra]
        cfg = cls(data, path)
        cfg.warnings = warnings
        return cfg

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def allow_list(self, kind: str) -> list[str]:
        return list(self.get(f"permissions.{kind}.allow", []) or [])
