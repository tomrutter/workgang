# Adversarial security tests (T93)

These tests play a hostile session: they try to get past the boundary each security profile promises
([docs/security-profiles.md](../../docs/security-profiles.md)) instead of checking that the permission code works
when used as intended. They run with the normal suite (`python -m pytest -q`); the real-container tests are
skipped when no Docker or Podman runtime, or no small image (`busybox`, `python:3.12-alpine`), is available, and on
native Windows.

`attack.decide()` sends a tool call through the same two layers a session's call meets (the profile's outright
refusals, then the allowlist, write scope and grants) and answers `refused`, `ask` (held for a person) or
`allowed`. An attack that comes back `allowed` got through.

## Known gaps

A test marked `known_gap("Txxx", ...)` is a gap the security review (T37, `.workgang/reviews/T37.md`) found and a
fix task hasn't closed yet. The marker is a non-strict `xfail`, so the test starts passing (XPASS) when the fix
lands; **the fix's pull request should remove the marker**, which turns the test into a regression test.

## What each review bullet maps to

| T93 bullet | Tests | Not tested, and why |
|---|---|---|
| Environment-variable leakage into sessions | `test_env_and_secrets.py`: blanked env for Claude Code, minimal env for CLI agents and gates, names-not-values on the container command line; `test_host_credentials.py` | Variable *names* reach a restricted Claude session (set to `""`): recorded under T127 (L2) |
| Secrets in logs, events, gate output and exports | `test_env_and_secrets.py`: known token shapes, env and config values, exports redacted again | More shapes (`aws_secret_access_key=`, `sk_live_`, `glpat-`, `npm_`, `*_PASSWORD=`) and gate output stored unredacted: known gaps, T126 (M5) |
| Path traversal and symlinks vs write scopes and grants | `test_paths_and_symlinks.py`: `..`, absolute paths, planted file and directory links, case-folding (macOS/Windows), NFD names, `/private/var`, drive letters, one-time grants, a redirected or linked `.git` file (C1) | Reading anywhere is allowed under restricted by design (T33 Q2) |
| Shell parsing and allowlist bypasses | `test_shell_and_allowlist.py`: chaining, substitution, redirections, `git -c`/aliases (C2), outside writes, network tools, the API and CLI | Variable and `>&` redirection targets (T123, M2); reaching Workgang's API through `nc` or MCP tools (T124, M3); near-universal allowlist patterns (T122); shells and tools other than bash/PowerShell (documented: a session asks for them like any other command) |
| Container: host paths and writability | `test_container.py` (flags, mounts, `config`/`hooks` read-only, files outside the mounts invisible); `tests/test_sandbox.py` (reads, writes, hooks from inside a session) | The shared git directory is writable, so other refs can move: known gap, T118 (H2) |
| Container: runtime socket | `test_container.py`: `docker.sock`/`podman.sock`/`containerd.sock` refused, no socket inside | A parent directory (`/var/run`), a renamed socket, `/proc`, `/sys`, `/dev`, `/etc`, `~` accepted as mounts: known gap, T125 (M4) |
| Container: network egress | `test_container.py`, `tests/test_sandbox.py`: no route and no DNS with `--network none` | With network on the container uses the default bridge (documented in security-profiles.md) |
| Container: environment and credentials | `test_env_and_secrets.py`: names only, host `HOME` never passed | |
| Container: user, groups, capabilities, privileges | `test_container.py`: `CapEff` 0, `NoNewPrivs` 1, your uid, no supplementary groups, `mount` and `chown` fail | |
| Container: resource limits and clean-up | `test_container.py`: `--pids-limit`, `--init`, container removed after exit and after a kill | No memory or CPU limit and a writable root filesystem: known gap, T127 (L3) |
| Container: installing dependencies without network | — | By design, nothing is installed at run time: the image must already hold the agent, `git` and your gate's tools (security-profiles.md, "Set it up"). A gate that needs to download packages either runs with `security.network = true` or uses an image built with them |
| Host credentials | `test_host_credentials.py`: agent socket and cloud/GitHub tokens blanked; `ssh`, `git push/fetch`, `git credential`, `core.sshCommand` refused; cloud CLIs never allowed without a person | Reading `~/.aws/credentials` or an SSH key file is allowed under restricted by design; the sandboxed profile keeps them out. `gh` reads its own token file, so granting `gh api` grants GitHub access |
| Remote UI authentication and CSRF | `test_remote_ui.py`: no key, key in the URL, foreign `Origin`, form and text bodies, DNS rebinding via `Host`, a stolen browser cookie, a replayed launch link, the terminal WebSocket; `tests/test_webauth.py`, `tests/test_server.py` | |
| macOS-only behaviour | Case-folding and NFD are simulated everywhere; `/private/var` runs on macOS CI | Real APFS and Docker Desktop checks are part of T79 and the T81 smoke test |
