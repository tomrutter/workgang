# T33 questions: security profiles and sandbox technology

For Tom. Answer in one line, e.g. "T33: all recommended except Q6 b". Review section 5.9; feeds T34–T37.
Today (SECURITY.md threat model): sessions run as you, with your whole environment (`runner/cli.py` passes
`{**os.environ}`, and the SDK inherits it). `Read`/`Glob`/`Grep`/`cat` are unconfined, the network is open,
and CLI presets use `--full-auto`/`--yolo`/`--allow-all-tools`.

**Q1. Which profile is the default?**
- a) `trusted-local` everywhere, with a start-up warning.
- b) `restricted` everywhere. Existing projects break on their first missing env var.
- c) `restricted` for new projects (`DEFAULT_TOML` writes `security.profile = "restricted"`). A config without the key means `trusted-local`, with a warning.
- **Recommended: c.** New users get the safe default, and existing configs keep working. This follows how T3 handled `schema = 1` in `DEFAULT_TOML`.

**Q2. What is restricted's default tool allowlist?**
- a) Today's per-kind allowlists, but `Read`/`Glob`/`Grep`/`cat`/`type` are confined to the worktree (plus `security.read_paths`), there are no web tools, and no project `.claude/settings` permission rules are loaded.
- b) A minimal list: read and edit only, and every Bash command asks.
- c) Today's allowlists unchanged; restricted differs only in env and network.
- **Recommended: a.** `permissions.inside()` already confines write tools, so this extends it to reads. `setting_sources=["project"]` lets a repo's own allow rules approve tools before `can_use_tool` runs. Check this in T34.

**Q3. Which environment variables are passed through?**
- a) A fixed minimal set: `PATH`, `HOME`/`USERPROFILE`, `TEMP`/`TMP`, `LANG`, plus on Windows `SYSTEMROOT`, `COMSPEC`, `PATHEXT`, `APPDATA`, `LOCALAPPDATA`. Then the auth variable (`auth.session_env`) and any names in `security.env`.
- b) Everything except names matching `*KEY*|*TOKEN*|*SECRET*`. That leaks `DATABASE_URL` and the like.
- c) Everything, as today.
- **Recommended: a.** Deny by default is the review's ask. The Windows names are required, or Python, npm and git fail on native Windows.

**Q4. What is the network default?**
- a) Off at the tool level: `WebFetch`, `WebSearch` and non-Workgang MCP servers are denied unless `security.network = true`. The docs say that allowed commands can still reach the network, and that only `sandboxed` enforces it.
- b) a), plus the SDK's own Bash sandbox (`SandboxSettings`, macOS/Linux only) with an allowed-domains list. That enforces it, but restricted then means something different on Windows.
- c) On.
- **Recommended: a.** It is honest and works the same on every OS. G1 rules out claiming a sandbox the OS doesn't enforce. Revisit b) after 0.3.

**Q5. What happens to other agent CLIs under restricted?**
- a) A CLI agent is refused unless its profile sets a `restricted_command` that uses the CLI's own limits (e.g. `codex exec --sandbox workspace-write`). Env filtering applies either way.
- b) Allowed with a warning.
- c) Always refused.
- **Recommended: a.** Workgang can't see a CLI's tool calls (`runner/cli.py`), so restricted must not silently run `--yolo` presets.

**Q6. Which sandbox technology on Linux?**
- a) An OCI container through Docker or rootless Podman: the worktree is bind-mounted, `--network none` by default, and only the granted env vars are passed.
- b) bubblewrap, or the SDK/Claude Code Bash sandbox. That covers Bash only, Claude only, and not Windows.
- c) The devcontainers CLI. It needs Node and its flags vary from project to project.
- **Recommended: a.** One runtime covers the Claude runner (through `claude.cli_path` pointing at a `docker run -i … claude` wrapper, since the SDK speaks over stdio) and the CLI runners alike. Note for T36: a worktree's `.git` file points into the main repo's `.git`, so that has to be mounted too.

**Q7. Which on macOS?**
- a) The same OCI container (Docker Desktop, Colima or Podman machine).
- b) Seatbelt (`sandbox-exec`, deprecated by Apple) or the SDK sandbox.
- **Recommended: a.** One code path and one image to test.

**Q8. Which on native Windows?**
- a) The same Linux container through Docker Desktop or Podman with the WSL2 backend, with Windows paths mounted.
- b) Native isolation: Windows Sandbox (Pro/Enterprise only, can't be automated) or AppContainer (large Win32 work).
- c) None in the first version.
- **Recommended: a.** Workgang itself stays native Windows. Only the agent process runs in a Linux container, so no POSIX calls are added to Workgang.

**Q9. Is Windows support required in the first version?**
- a) Yes, through Q8 a). `workgang doctor` checks the runtime, and T36's integration test is skipped when no runtime is present (the Windows CI runner has none).
- b) No: Linux and macOS first, and Windows reports "sandboxed profile unavailable".
- **Recommended: a.** Workgang is developed on Windows, and Q6–Q8 a) cost nothing extra there. The risk is mount speed and long paths, which `doctor` already warns about.

**Q10. Who reviews the security-sensitive code independently?**
- a) T37 as planned: an Opus session that wrote none of T31/T34/T36 reads it fresh, and Tom approves the findings.
- b) a), plus a second agent review from a different model family (a CLI agent profile).
- c) An outside human reviewer.
- d) a) for 0.3, plus an outside human review (Tom names who) before any doc calls `sandboxed` production-ready.
- **Recommended: d.** It doesn't block 0.3 on finding a person, but the strongest claim waits for human eyes.

## Draft decision-log entry

```
Security profiles (T33). Three profiles: trusted-local, restricted, sandboxed. New projects get
`security.profile = "restricted"`; a config without the key means trusted-local, with a start-up warning. Restricted =
today's per-kind allowlists with reads confined to the worktree (+ `security.read_paths`), no web tools,
no project `.claude/settings` permission rules. Env: minimal set (PATH, HOME/USERPROFILE, TEMP/TMP, LANG;
Windows SYSTEMROOT, COMSPEC, PATHEXT, APPDATA, LOCALAPPDATA) + auth var + `security.env`. Network is off at the
tool level only; docs say commands can still reach it. CLI agents need a `restricted_command` that uses their own
sandbox flags. Sandboxed = an OCI container (Docker/rootless Podman) on Linux, macOS and Windows (WSL2
backend). The worktree is mounted, `--network none` by default, and Claude runs through a `cli_path` wrapper. Windows is
required in v1. Review: T37 fresh-context agent review for 0.3; an outside human review before docs call
sandboxed production-ready.
```
