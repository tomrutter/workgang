# Security profiles

A security profile decides what a session may do beyond Workgang's per-kind allowlists. There are three:
`trusted-local`, `restricted` and `sandboxed`. Pick one with `security.profile` in `.workgang/config.toml`, and
override it for a task kind (`[security.kinds]`) or a single task (`[security.tasks]`). The other settings are
described in [Configuration](configuration.md).

This page says exactly what each profile enforces and what it does not. Where it says "not enforced", a session
can do that thing, even if Workgang would refuse a tool call that asks for it directly.

!!! warning "Not yet reviewed"
    The sandboxed profile has not had its independent security review yet (T37, then an outside human review).
    Until then, treat it as defence in depth, not as a boundary you would trust with hostile code.

## At a glance

| | `trusted-local` | `restricted` | `sandboxed` |
|---|---|---|---|
| Who runs the agent | You, on your machine | You, on your machine | A container (Docker or rootless Podman) |
| Platforms | All | All | Linux and macOS. On native Windows it is reported as "sandboxed profile unavailable" |
| Agents | All | Claude; agent CLIs with a `restricted_command` | Agent CLIs (`type = "cli"`). Not the Claude backend yet |
| Reading files | Anything you can read | Anything you can read | Only what is mounted, plus the image's own files |
| Writing files | Anything you can write | File tools and visible shell writes stay in the worktree. Programs those commands start can write anywhere | Only the worktree, the session's own git directory and `write_paths`. The repository's git directory is read-only. Anything else is written inside the container and discarded |
| Environment variables | All of yours | A minimal set, plus the agent's credentials and `security.env` | The same set as restricted, without host-specific paths |
| Network | On | On. With `security.network = false`, the network tools are off, but commands can still reach the network | With `security.network = false`, there is no network at all (`--network none`) |
| Gate commands and command checks | On your machine, with your whole environment | On your machine, with the restricted environment | In the task's container, like the agent |

## Refused under every profile

A session's tool calls may not name Workgang's own API (the server's port, in a shell command or in the arguments
of a web, MCP or unknown tool), run a network client that reads its URLs from a file (`curl -K`), or run the
`workgang` CLI. Under `restricted`, browser-automation MCP tools may not open a loopback address at all. These checks
read the text of a call and work for agents whose tool calls Workgang sees one by one (Claude). They are not what
stops a session from approving its own permission requests: the per-run control key is (see
[Sessions can't act as you through the API](configuration.md#sessions-cant-act-as-you-through-the-api)). The merge
gate's write-scope check on the real diff also applies under every profile.

## Gate commands and acceptance checks

Gate commands (`gate.commands` and the scoped gate groups), `command` acceptance checks and integration commands
run code the session wrote: a `conftest.py`, `package.json` scripts, a `Makefile`. So Workgang runs them with the
same confinement the session had (security finding H1):

- **trusted-local**: on your machine, in the worktree, with your whole environment (as before).
- **restricted**: on your machine, in the worktree, with only the restricted environment: `PATH`, `HOME`,
  `TEMP`/`TMP`/`TMPDIR`, `LANG`, the Windows system variables and the names in `security.env`. The agent's
  credentials and Workgang's own variables (its control key, tokens) are not passed. If your gate needs a variable
  such as `VIRTUAL_ENV` or `DATABASE_URL`, add it to `security.env`.
- **sandboxed**: inside a container started the same way as the agent's: the worktree and the shared git directory
  (read-only) mounted at the same paths (taken from Workgang's record of the worktree, never from its `.git` file),
  `read_paths` and `write_paths`, the `security.network` setting and the restricted environment passed by name.
  The command runs as `sh -c "<command>"`, so **the image must contain the tools your gate uses** (your test
  runner, `npm`, `make`). If the sandbox can't run (no runtime, no image, a changed `.git` file), the command does
  not run on your machine instead: a gate command fails and an acceptance check is recorded as an error.

Before every command under restricted and sandboxed, the worktree's `.git` file is checked against Workgang's
record, and nothing runs in a worktree whose file was changed. `GIT_DIR` is not exported to the commands, so a
test suite that creates repositories of its own doesn't write into the task's git directory.

What these commands print is redacted before it is kept: the evidence row (its inline output and command), the full
log under `.workgang/evidence/` and the integration logs all go through the same secret redactor as events, and the
log endpoints redact again when they serve a file (security finding M5). The values of the variables named in
`security.env` count as secrets whatever their names, so a gate that prints `DATABASE_URL` stores
`[redacted:env:DATABASE_URL]`.

Integration commands (`gate.integration_commands`) run on a candidate that holds several tasks' code, so they run
under the strictest profile among the project's profile and the profiles of the tasks in the candidate.

What is left over:

- Under trusted-local, gate commands have everything you have.
- Under restricted, the commands still run on your machine. Only the environment is filtered: the code they run
  can read your files, write anywhere you can and reach the network, whatever `security.network` says.
- The gate log says how its commands ran (for example `[restricted: commands run with the restricted
  environment]`).

## trusted-local

Sessions run as you, with your whole environment. Workgang checks the tools Claude Code would ask about against the
allowlist. Claude Code's own read-only tools run without a check. A config without `security.profile` runs like
this and prints a warning at start-up.

## Under every profile, for Claude sessions

- **Sub-agents.** A sub-agent's own tool calls go through the same `PreToolUse` check as the session's, against the
  same allowlist, grants and profile, so a sub-agent can't do what its parent couldn't. Under `trusted-local` the
  `Task`/`Agent` call that starts a sub-agent isn't checked itself; the calls it makes are. This relies on Claude
  Code sending sub-agents' calls to the session's hooks, which it does, and the Agent SDK (with the Claude Code it
  bundles) is pinned to an exact version, so an upgrade that changed it would be a reviewed change (security
  finding I2).
- **An MCP server named `workgang`.** Workgang's own tools (`mcp__workgang__*`) pass its checks without an
  allowlist entry. A worktree whose `.mcp.json` defines a server whose name would give its tools that prefix
  (`workgang`, `WorkGang`, `work-gang`...) can't start a Claude session: the session fails with a message that
  names the server (security finding I5). `.mcp.json` is also a control file, so such a change never lands on
  main without your approval.
- **Kinds chosen by planners.** A planning session picks the kind of each task it proposes. If `security.kinds`
  gives a kind a weaker profile than `security.profile`, Workgang warns at start-up: a planner could route work to
  that kind. Proposals are drafts until you approve them, so check their kinds then, or name tasks one by one in
  `[security.tasks]` instead (security finding I3).

## restricted

`workgang init` writes this profile for new projects. What it enforces, for the Claude backend:

- Every tool call is checked against the allowlist, including reads and Claude Code's coordination built-ins.
  Allow rules in a repository's `.claude/settings` don't count.
- File tools may write only inside the task worktree. Shell commands may not write to, move into or `cd` into
  places outside it, as far as the command line shows.
- Only the minimal environment reaches the session: `PATH`, `HOME`, `TEMP`/`TMP`/`TMPDIR`, `LANG` (and the
  Windows system variables), Claude Code's credentials for `claude.auth`, and the names in `security.env`.
  The *names* of your other variables still reach a Claude session, with empty values: the Agent SDK starts Claude
  Code with Workgang's environment plus overrides and has no way to remove a variable, so Workgang sets each one
  to `""` (security finding L2, accepted). A session can see which variables you have, never their values. Agent
  CLIs and gate commands get only the minimal set, without the other names.
- Shell tools other than `Bash` (Claude Code's `PowerShell` tool, an MCP server's shell tool: any tool that takes a
  `command`) get the same refusals as `Bash`: Workgang's API and CLI, network commands and visible outside writes
  (security finding I4). They also need an allowlist entry or a person's answer, like any other tool.
- With `security.network = false`: `WebFetch`, `WebSearch`, MCP servers other than Workgang's, `curl`/`wget` and
  friends, and remote git commands are refused.

What restricted does **not** enforce: it checks what a tool call *says*, not what the program does. A test suite,
a build script or `python -c` started by an allowed command can read your files, write anywhere you can and reach
the network. `HOME` is kept and reads are allowed anywhere (T33), so `~/.aws`, `~/.config/gh`, `~/.ssh` and your
browser profile are readable: keep credentials you don't want sessions to read out of your home folder, or use
`sandboxed`. Agent CLIs are confined only by their own `restricted_command` flags. Gate commands and acceptance checks get the restricted environment but
also run on your machine (see [Gate commands and acceptance checks](#gate-commands-and-acceptance-checks)).

## sandboxed

The agent process runs in an OCI container (decided in T33). Everything that restricted does still applies to the
tool calls Workgang can see. On top of that, the operating system enforces the following for the agent **and every
program it starts**:

### What is enforced

- **Files it can see.** Only these host paths are mounted:
    - the task worktree, read-write, at the same path as on the host;
    - the repository's shared git directory (`git rev-parse --git-common-dir`), **read-only**: nothing in the
      container can move `main`, other tasks' branches or `workgang/pre-*` rollback tags, or change objects,
      `config` or hooks there (security finding H2);
    - the session's own git directory, read-write (see [Commits in the sandbox](#commits-in-the-sandbox));
    - `security.sandbox.read_paths` (read-only) and `security.sandbox.write_paths` (read-write);
    - a private `/tmp`, also used as `HOME`, which disappears when the container stops.

    Nothing else from your machine is visible: not your home folder, not the main checkout's working files, not
    other worktrees. These are refused as mounts, at start-up and again when a container starts (security finding
    M4): paths that are not absolute; `/` itself; your home folder and any folder that holds it (`/home`,
    `/Users`); container runtime sockets (`docker.sock`, `podman.sock`, `containerd.sock`) and any other Unix
    socket; and any folder that holds a runtime's socket or lies inside a runtime's own folder: `/run`,
    `/var/run`, `$XDG_RUNTIME_DIR`, `/run/user/<uid>`, the folder of the socket `DOCKER_HOST` names, and under your
    home `.docker` (Docker Desktop), `.colima`, `.rd` (Rancher Desktop), `.orbstack`, `.lima`,
    `.local/share/containers` and `.config/containers` (Podman). Symlinks are resolved first and case is ignored,
    so a link to a socket, or `~/.Docker` on macOS's case-insensitive disk, doesn't get round the check.
- **Network.** With `security.network = false` the container gets `--network none`: no route to the internet, your
  LAN or Workgang's API.
- **Environment.** Only the restricted profile's variables, the CLI profile's `pass_env` and `env`, and
  `security.env` are passed in, by name (`--env NAME`), so their values never appear on a command line. `PATH`,
  `HOME` and the Windows variables come from the image, not from your machine.
- **User and privileges.** The container runs as your user id (Docker: `--user uid:gid`; rootless Podman:
  `--userns keep-id`; rootless Docker: the container's root, which is mapped to you), with every Linux capability
  dropped, `no-new-privileges`, and at most 4096 processes.
- **Limits** (security finding L3). By default the container gets at most 4 GB of memory (`--memory 4g`) and 2 CPUs
  (`--cpus 2`, or fewer if the runtime has fewer), and its root filesystem is read-only (`--read-only`): it can
  write only to its mounts and to two private tmpfs folders, `/tmp` (also `HOME`) and `/var/tmp`, which vanish
  with the container and count against the memory limit. A runaway test or a fork bomb is stopped by the runtime
  instead of taking your machine down, and nothing can change the image's programs during the run. Change them
  with `memory`, `cpus` and `read_only` in `[security.sandbox]` (see [Setting it up](#setting-it-up)); gate commands
  get the same limits.
- **Clean-up.** Containers run with `--rm` and a `workgang.task=<id>` label. When a run is cancelled (timeout,
  take-over, cancel), Workgang removes the container as well as stopping the client.
- **Gate commands and acceptance checks.** They run in a container of their own, with the same mounts (except the
  session's own git directory: git is read-only for them), network setting and environment as the agent's (see [Gate commands and acceptance checks](#gate-commands-and-acceptance-checks)).
- **No silent fallback.** If the profile is asked for (as `security.profile`, or under `kinds` or `tasks`) and
  the sandbox can't run, Workgang stops at start-up with "sandboxed profile unavailable" and the reason. The task
  page and the API show a session as sandboxed only while a sandbox is actually confining it.

### What is not enforced

- **The network, by default.** `security.network` is on by default (T33). With it on, the container uses the
  runtime's default bridge network and can reach the internet and anything your machine can route to. On Docker
  Desktop (macOS) that includes services on your Mac through `host.docker.internal`, so Workgang's API may be
  reachable for reading (changes need the control key, which the container never gets), and on Linux it includes
  services listening on your LAN address, `workgang serve --lan` among them. Set `security.network = false` to cut
  the container off. Workgang doesn't add a firewall rule against the host gateway when the network is on, because
  that needs root and differs per runtime and platform (security finding L3, accepted).
- **Staged changes.** What the agent staged but didn't commit is unstaged when the session ends (the files stay
  as they are, and the merge gate commits them).
- **A ref moved in the instant Workgang moves one itself.** The ref record takes a ref move Workgang makes as its
  own; a move by something else in the same instant would be taken with it. With the read-only mount, a container
  can't move refs at all.
- **What you mount.** Anything in `read_paths` or `write_paths` is fully visible to the agent. Never mount your
  home folder, credentials or a runtime socket.
- **The image.** Workgang checks that the image is a well-formed reference
  (`[registry[:port]/]name[:tag][@digest]`, the name in lower case) and ends the runtime's options with `--` before
  it, but it doesn't check what the image contains. Its own files, and anything it has baked in, are visible to
  the agent.
- **Disk use.** Writes to the worktree and to `write_paths` aren't limited in size (the tmpfs folders are, by the
  memory limit).
- **The container runtime.** A container shares the host kernel (on Linux) or the Docker Desktop / Podman machine
  VM (on macOS). Its isolation is as strong as your runtime's: a kernel or runtime flaw can break it. Rootless
  Podman or rootless Docker limit the damage of such a flaw to your own user.
- **Claude sessions.** The Claude backend can't run sandboxed yet, so a task it would run under `sandboxed` is
  refused with an "unsupported" error (and `workgang doctor` warns). Use an agent CLI profile for sandboxed tasks,
  or set those task kinds to `restricted`.
- **Native Windows.** There is no sandbox on native Windows in this version. Use `restricted` there.

### Commits in the sandbox

Because the repository's git directory is read-only in the container (security finding H2), Workgang gives each
sandboxed session in a task worktree a git directory of its own, `<git dir>/workgang-sandbox/<task>`, and mounts it
over the worktree's entry in the repository (`<git dir>/worktrees/<task>`, the folder the worktree's `.git` file
names). It holds copies of the worktree's `HEAD`, index and `info`, the repository's `config`, `info`, hooks and refs
as they were when the session started, and an empty object store that reads the repository's objects through
`alternates`. The agent uses git as usual: `git log main`, `git commit`, `git rebase`. Whatever it does to refs,
including `main`, happens only there.

When the session ends (or is stopped), Workgang reads the commit the session's `HEAD` names from those files, without
running git on them, copies the objects that commit needs into the repository with `git pack-objects | git
index-pack` (every object is hashed again, so a file whose content doesn't match its name never gets in), checks that
the commit is complete, and moves `workgang/<task>` to it with a compare-and-swap. Nothing else is taken, and the
folder is deleted. If the commits can't be taken, the session fails, its files stay in the worktree, and the branch
doesn't move. If Workgang stopped while a session ran, the next run of the task takes what that session left first.

Gate commands and acceptance checks get no git directory of their own: git is read-only for them.
`security.sandbox.write_paths` can't name the repository's git directory or a folder in it (Workgang refuses to
start the container); a folder that holds the whole repository is allowed, because the read-only mount goes over it.

**Landing checks Workgang's record of refs.** As a second line of defence, in case a mount is ever too broad,
Workgang keeps a record of `main`, the `workgang/` branches and the `workgang/pre-*` tags while a sandboxed session
runs, and every ref move Workgang makes itself (landings, rollback tags, other tasks' commits it takes) updates it.
When the session ends, a ref that differs from the record moved without Workgang: the session fails, and the ref is
written to `<git dir>/workgang-sandbox/refs-moved.json`. While an entry there is not back (the ref again holds what
Workgang expected and no longer carries what was found), Workgang won't rebase onto main, land, or roll back main or
that task's rollback tag, and it never lands a candidate that carries a commit that was found. The refusal says
which refs moved and what Workgang expected. Branches of other tasks that are checked out in their own worktree and
not running sandboxed are left out of the record, because their own (unsandboxed) sessions move them.

If you moved one of those refs yourself while a sandboxed session ran (a commit on `main` by hand, say), delete
`refs-moved.json` after checking. Otherwise put each ref back (`git update-ref <ref> <expected sha>`) and look at
the commits that were found.

### Setting it up

1. Install Docker or rootless Podman (on macOS, one of the runtimes under [On macOS](#on-macos)), and check that
   `docker info` (or `podman info`) works without `sudo`. On macOS, the worktree folder (`git.worktree_root`) and
   the repository must be in folders the runtime's VM shares.
2. Build an image with your agent CLI and `git` installed, for example:

    ```dockerfile
    FROM node:22-slim
    RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
        && rm -rf /var/lib/apt/lists/* && npm install -g @openai/codex
    ```

3. Configure it:

    ```toml
    [security]
    profile = "sandboxed"
    network = false              # no network in the container; leave it out to keep the network on
    env = ["DATABASE_URL"]       # extra variables the agent gets

    [security.sandbox]
    image = "my-agent:1"         # required
    runtime = "auto"             # auto (Docker, then Podman), docker or podman
    read_paths = []              # extra host paths, mounted read-only
    write_paths = []             # extra host paths, mounted read-write
    memory = "4g"                # memory limit (Docker's units: 512m, 4g...); "" for none
    cpus = 2                     # CPU limit, capped at what the runtime has; 0 for none
    read_only = true             # read-only root filesystem, with private /tmp and /var/tmp

    [agents.codex]
    type = "cli"
    preset = "codex"
    pass_env = ["OPENAI_API_KEY"]
    # sandboxed_command = [...]  # optional: a different command inside the container (default: `command`)
    ```

    An agent that needs the network to reach its model provider needs `security.network = true`.

    With the read-only root, an image whose tools write outside `/tmp`, `/var/tmp` and `HOME` while they run (into
    `/root` or `/usr/local`, say) fails with "Read-only file system": set `read_only = false`, or point the tool at
    `/tmp` in the image. A runtime that can't apply limits (rootless Podman or Docker on cgroups v1) ignores them
    with a warning, or refuses to start the container; set `memory = ""` and `cpus = 0` there.

4. Run `workgang doctor`. It checks the platform, that the runtime is reachable (and, on macOS, which VM it runs
   in), that the image is set and pulled (a container without a network can't pull it), that the mounts exist, and
   which configured agents can't run in the sandbox. With the image pulled, it also starts a throwaway container
   to check that the worktree folder and the repository's git directory are shared with the container and writable,
   that files written there come back owned by you, and that `--network none` leaves the container with only a
   loopback interface.

### On macOS

A Mac can't run Linux containers directly: every runtime starts a small Linux VM and runs the containers in it.
The container settings above are applied by the runtime inside that VM, so `--network none`, the dropped
capabilities and `no-new-privileges` hold there as they do on Linux; your Mac's firewall plays no part. These
runtimes work:

| Runtime | Shared with the VM by default | To share another folder |
|---|---|---|
| Docker Desktop | `/Users`, `/Volumes`, `/private`, `/tmp`, `/var/folders` | Settings > Resources > File sharing, then Apply & restart |
| OrbStack | Your home folder, `/Volumes` and most of the filesystem | Usually nothing to do |
| colima | Your home folder and `/tmp/colima` (older versions mount the home folder read-only) | `colima start --edit`, add the folder under `mounts:` with `writable: true` |
| Podman machine | Your home folder (`containers.conf` sets the default; recent versions add `/private` and `/Volumes`) | `podman machine init -v /path:/path` (recreate the machine) |
| Rancher Desktop (moby) | Your home folder and `/Volumes` | Its lima `override.yaml` |

Things that differ from Linux:

- **Shared folders.** A folder the VM doesn't share either fails to mount ("mounts denied", Docker Desktop) or
  shows up empty inside the container (colima, Podman). Workgang checks the worktree folder and the git directory
  with a throwaway container before the first sandboxed session of each run, and refuses to start the session
  with "sandboxed profile unavailable" and the fix for your runtime, instead of letting the agent work in an empty
  folder. `workgang doctor` runs the same check.
- **File ownership.** Files written in the container come back owned by you with each runtime above, because
  their file sharing maps the VM's user to yours. The doctor check confirms it.
- **The network when it is on.** The container can reach your Mac through `host.docker.internal` (Docker
  Desktop, OrbStack) or the VM's gateway (colima, Podman), so services that listen on your Mac, including
  `workgang serve`, are reachable. Requests that change something still need the control key, which sessions
  never get. Set `security.network = false` to cut the container off.
- **Speed.** File access through the VM's file sharing is slower than a local disk, and each gate command starts
  a container. On Linux, starting one adds about 0.4 s to each gate command (measured with the demo project's
  gate); on a Mac, expect more, and more again with many small files (`node_modules`, big git histories). The
  figure for a Mac is recorded below once measured.

| Measured | Linux, Docker 29 | macOS |
|---|---|---|
| One gate command, `python -m compileall` on the demo project | 0.45 s in a container, 0.05 s on the host | Not yet measured (T81) |

Inside the container, the CLI runs its profile's `sandboxed_command` (or `sandboxed_resume_command` to resume) if
set, otherwise its normal `command`. The container, not the CLI's own flags, does the confining. The `restricted_command`
is not used.
