# Security policy

## Supported versions

Workgang is pre-1.0. Security fixes go into the latest release only.

## Reporting a vulnerability

Please **don't open a public issue**. Report it privately through GitHub's [private vulnerability reporting](https://github.com/tomrutter/workgang/security/advisories/new). Include what you found, how to reproduce it, and what an attacker could do with it.

You should get an acknowledgement within a week. Once a fix is ready, it will be released and credited to you in the advisory, unless you'd rather stay anonymous.

## What's in scope

Workgang runs AI coding sessions on your machine and exposes a local web server, so these matter most:

- **The web server and its token.** Anyone who can reach the server with the token can approve permissions, answer questions, take over sessions in a terminal and spend your budget. By default it binds to `127.0.0.1`. A bypass of the token check, or a way for a web page in your browser to drive the API, is in scope.
- **The permission allowlist.** A way for a session to run a command, or write a file outside its worktree, without matching the allowlist or raising a permission request is in scope.
- **Write scopes and the merge gate.** A way to land changes on main that skip the gate checks is in scope.
- **Secrets.** Workgang should never write API keys into `config.toml`, the state database, logs or the ledger.

Out of scope: vulnerabilities in Claude Code, the Claude Agent SDK or the models themselves (report those to [Anthropic](https://www.anthropic.com/responsible-disclosure-policy)), and anything that needs you to have already allowed a dangerous command in your permissions.

## Running Workgang safely

- Keep the server on `127.0.0.1`. For remote access use a private network such as Tailscale, never a public port. See [Remote access](docs/remote-access.md).
- Review the per-kind allowlists in `.workgang/config.toml` before adding broad patterns such as `Bash(*)`.
- Set caps before leaving unattended mode running. See [Ledger and caps](docs/ledger-and-caps.md).
- Treat the repos Workgang manages like any repo an agent works in: don't keep production credentials in them.
