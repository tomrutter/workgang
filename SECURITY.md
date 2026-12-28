# Security policy

## Supported versions

Workgang is pre-1.0. Security fixes go into the latest release only.

## Reporting a vulnerability

Please **don't open a public issue**. Report it privately through GitHub's [private vulnerability reporting](https://github.com/tomrutter/workgang/security/advisories/new). Include what you found, how to reproduce it, and what an attacker could do with it.

You should get an acknowledgement within a week. Once a fix is ready, it will be released and credited to you in the advisory, unless you'd rather stay anonymous.

## Threat model

Workgang coordinates AI coding sessions on your own machine. It is not a sandbox. This is what it does and doesn't protect against today.

**What Workgang assumes.** You trust the repository, its gate commands and the agent CLIs you configure. Sessions run as your user, with your environment variables and your network access. The person who can reach the web server with its token is you.

**What it protects.**

- **Main.** Nothing lands on main without passing the merge gate: a rebase, your gate commands, the write-scope check on the branch's diff and, if enabled, a reviewer. Every merge is tagged so it can be rolled back.
- **The decisions that need you.** For Claude sessions, every tool call is checked against the allowlist for the task's kind. Anything else, including Edit-tool writes outside the write scope and shell commands with `$(` or backticks, waits for your answer in the inbox. Edit-tool writes outside the worktree are always refused. What you approve is recorded as a grant: once for that exact command and working directory, or a pattern for a task (the default for "always"), a plan or the project, optionally expiring. Patterns that cover nearly everything (`Bash([!z]**)`, `Bash(*-*)`, `Write([!~]*)`) can't be granted, and the pattern Workgang suggests never carries glob characters from the session's command. Grants can be listed and revoked, and each grant, use and revocation is in the event history. The check runs in a `PreToolUse` hook, before Claude Code's own permission rules, so `permissions.allow` rules in the repository's `.claude/settings.json` can't approve a call the allowlist doesn't. Claude Code's read-only built-ins that never prompt (Read, Glob, Grep, TodoWrite and similar) are left to Claude Code.
- **The web server against web pages.** A page open in your browser can't drive the API, even without a token. Requests other than `GET`/`HEAD`/`OPTIONS` and WebSocket connections from another origin are refused, request bodies must be `application/json` (so a cross-site form or `text/plain` fetch, which needs no CORS preflight, fails), and the server answers only to `localhost`, IP addresses, its bind host and `server.allowed_hosts`, which defeats DNS rebinding. `GET /api/settings` doesn't return the token or other secrets.
- **Phones and other devices.** A device signs in only with a pairing code made on the computer running
  Workgang: single use, valid 10 minutes, with wrong codes rate limited per address and locked out after 20 in
  an hour. It gets an `HttpOnly`, `SameSite=Strict` session cookie (`Secure` over HTTPS) that expires after
  14 days unused or 30 days in all; only a hash is stored. Devices can be listed and signed out in Settings,
  and answers from a device record which device it was. Terminal take-over, grants beyond one task, caps,
  rollback and pairing are refused from a paired device. Off localhost, only private and Tailscale client
  addresses may connect (`server.allowed_clients` narrows it).
- **Git hooks in task worktrees.** Workgang's own git calls in a task worktree (commits, rebases, ref updates) run the hooks from the primary checkout or `.git/hooks`, never hooks a session wrote under a relative `core.hooksPath` such as husky's `.husky/_` (T128; see [Configuration](docs/configuration.md#git-hooks-in-task-worktrees)).
- **Your budget.** Spending caps stop Claude runs, and task caps stop new tasks, when a limit is reached.

**What it doesn't protect against.**

- **What an allowed command does.** The allowlist decides which commands run, not what they do. `Bash(npm run*)` runs whatever the project's scripts say, as your user.
- **Reads.** The default allowlists let sessions read any file your user can, including files outside the repository.
- **Network access.** Sessions can reach the network through any tool or command they are allowed to run.
- **Writes outside the worktree through shell commands, and other side effects.** The write scope is checked against the branch's diff when the task tries to merge. It decides what reaches main; it can't see or undo anything a session did outside its branch.
- **Other agent CLIs.** Codex, Gemini, Copilot and similar CLIs run with the permissions their own command-line flags give them. Workgang doesn't check their tool calls; only the merge gate applies.
- **Prompt injection.** Content a session reads (files, issues, web pages) can steer it within the tools it is allowed.
- **Claude Code's prompt-free built-ins under `trusted-local`.** Under `trusted-local`, the built-ins that never prompt (Read, Glob, Grep, TodoWrite, `Task` and similar) are left to Claude Code. Under `restricted` and `sandboxed` they are checked against the allowlist like every other tool. Under every profile, a sub-agent's own tool calls go through the same check as its parent's ([Security profiles](docs/security-profiles.md#under-every-profile-for-claude-sessions)).
- **Other parts of the repository's Claude Code settings.** Sessions load the repository's `.claude/settings.json` for `CLAUDE.md` and skills. Its hooks, environment and other settings apply as they would in your own Claude Code; only its permission rules are overridden by the allowlist. A session allowed to edit that file in its worktree can change what later sessions in the same worktree load. It can't land such a change on main by itself: a branch that changes `.claude/`, `.mcp.json`, `.workgang/` or other [control files](docs/configuration.md#changes-to-control-files-need-your-approval) waits at the merge gate for a person's approval.
- **Anyone who can reach the server without a token.** Without a token, any program on your machine (not a web page) can use the API. Set a server token (`WORKGANG_TOKEN` or the token file, never `config.toml`) if other users share the machine. Requests that change something need the per-run control key, which lives only in the server's memory and the page you signed in with through the single-use link `workgang serve` prints; sessions never get it, and a desktop browser's cookie alone only reads (T121). Tool calls that name the server's port in any form, network clients that read their URLs from a file (`curl -K`), and the `workgang` CLI are also refused under every profile, and browser-automation MCP tools may not open loopback addresses under `restricted` (T34, T124), but those checks only read the call's text: the control key is the protection, not them. A program an allowed command starts runs as your user, though, and could still change `state.db` directly or read another process's memory; only an OS sandbox closes that.

The `restricted` security profile (the default for new projects; see [Configuration](docs/configuration.md#security-profiles)) checks every tool call against the allowlist, refuses visible writes outside the worktree (including through `>& file`, `$HOME`, `%USERPROFILE%` and other variables, which it expands from the session's environment, treating unknown ones as outside), passes only a minimal environment and can turn the network tools off. It checks tool calls, not what the programs they start do. The `sandboxed` profile runs agent CLIs and their gate commands in a container ([Security profiles](docs/security-profiles.md)); it doesn't support the Claude backend yet. Otherwise, keep allowlists narrow, keep secrets you don't want sessions to see out of the environment Workgang runs in, and run it in a VM or container of your own if you need isolation.

**What has been checked.** The [security review](docs/security-review.md) lists, for each release, what each profile enforces and the test that shows it, the container specification, the results of the adversarial tests in `tests/security/`, and every finding of the internal review with its status.

## What's in scope

Workgang runs AI coding sessions on your machine and exposes a local web server, so these matter most:

- **The web server, its token and device sessions.** A way to sign in without a pairing code, to reuse a code, or to use a signed-out session is in scope. Anyone who can reach the server with the token can approve permissions, answer questions, take over sessions in a terminal and spend your budget. By default it binds to `127.0.0.1`. A bypass of the token check, or a way for a web page in your browser to drive the API, is in scope.
- **The permission allowlist.** A way for a session to run a command, or write a file outside its worktree, without matching the allowlist or raising a permission request is in scope.
- **Write scopes and the merge gate.** A way to land changes on main that skip the gate checks, including the write-scope check on the diff, is in scope.
- **Secrets.** Workgang should never write API keys into `config.toml`, the state database, logs or the ledger.

Out of scope: vulnerabilities in Claude Code, the Claude Agent SDK or the models themselves (report those to [Anthropic](https://www.anthropic.com/responsible-disclosure-policy)), anything that needs you to have already allowed a dangerous command in your permissions, and the limits listed under [What it doesn't protect against](#threat-model).

## Running Workgang safely

- Keep the server on `127.0.0.1`. For a phone, use `workgang serve --lan` on a trusted home network or a private network such as Tailscale, never a public port. Same-WiFi mode is plain HTTP: anyone on that network can read the traffic, so don't use it on shared WiFi. See [Remote access](docs/remote-access.md).
- Review the per-kind allowlists in `.workgang/config.toml` before adding broad patterns such as `Bash(*)`.
- Set caps before leaving unattended mode running. See [Ledger and caps](docs/ledger-and-caps.md).
- Treat the repos Workgang manages like any repo an agent works in: don't keep production credentials in them.
