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
| Writing files | Anything you can write | File tools and visible shell writes stay in the worktree. Programs those commands start can write anywhere | Only the worktree, the shared git directory and `write_paths`. Anything else is written inside the container and discarded |
| Environment variables | All of yours | A minimal set, plus the agent's credentials and `security.env` | The same set as restricted, without host-specific paths |
| Network | On | On. With `security.network = false`, the network tools are off, but commands can still reach the network | With `security.network = false`, there is no network at all (`--network none`) |
| Gate commands and command checks | On your machine, with your whole environment | On your machine, with the restricted environment | In the task's container, like the agent |

## Refused under every profile

A session's shell commands and web fetches may not call Workgang's own API (the server's port) or run the
`workgang` CLI. That way, a session can't approve its own permission requests. These checks read the command line
and work for agents whose tool calls Workgang sees one by one (Claude). The merge gate's write-scope check on the
real diff also applies under every profile.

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
  mounted at the same paths (taken from Workgang's record of the worktree, never from its `.git` file),
  `read_paths` and `write_paths`, the `security.network` setting and the restricted environment passed by name.
  The command runs as `sh -c "<command>"`, so **the image must contain the tools your gate uses** (your test
  runner, `npm`, `make`). If the sandbox can't run (no runtime, no image, a changed `.git` file), the command does
  not run on your machine instead: a gate command fails and an acceptance check is recorded as an error.

Before every command under restricted and sandboxed, the worktree's `.git` file is checked against Workgang's
record, and nothing runs in a worktree whose file was changed. `GIT_DIR` is not exported to the commands, so a
test suite that creates repositories of its own doesn't write into the task's git directory.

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

## restricted

`workgang init` writes this profile for new projects. What it enforces, for the Claude backend:

- Every tool call is checked against the allowlist, including reads and Claude Code's coordination built-ins.
  Allow rules in a repository's `.claude/settings` don't count.
- File tools may write only inside the task worktree. Shell commands may not write to, move into or `cd` into
  places outside it, as far as the command line shows.
- Only the minimal environment reaches the session: `PATH`, `HOME`, `TEMP`/`TMP`/`TMPDIR`, `LANG` (and the
  Windows system variables), Claude Code's credentials for `claude.auth`, and the names in `security.env`.
- With `security.network = false`: `WebFetch`, `WebSearch`, MCP servers other than Workgang's, `curl`/`wget` and
  friends, and remote git commands are refused.

What restricted does **not** enforce: it checks what a tool call *says*, not what the program does. A test suite,
a build script or `python -c` started by an allowed command can read your files, write anywhere you can and reach
the network. Agent CLIs are confined only by their own `restricted_command` flags. Gate commands and acceptance checks get the restricted environment but
also run on your machine (see [Gate commands and acceptance checks](#gate-commands-and-acceptance-checks)).

## sandboxed

The agent process runs in an OCI container (decided in T33). Everything that restricted does still applies to the
tool calls Workgang can see. On top of that, the operating system enforces the following for the agent **and every
program it starts**:

### What is enforced

- **Files it can see.** Only these host paths are mounted:
    - the task worktree, read-write, at the same path as on the host;
    - the repository's shared git directory (`git rev-parse --git-common-dir`), read-write so the agent can commit;
      its `config` file and `hooks` folder are mounted **read-only** over it, because both name programs Workgang
      runs on your machine;
    - `security.sandbox.read_paths` (read-only) and `security.sandbox.write_paths` (read-write);
    - a private `/tmp`, also used as `HOME`, which disappears when the container stops.

    Nothing else from your machine is visible: not your home folder, not the main checkout's working files, not
    other worktrees. Paths that are not absolute, `/` itself and container runtime sockets (`docker.sock`,
    `podman.sock`) are refused as mounts.
- **Network.** With `security.network = false` the container gets `--network none`: no route to the internet, your
  LAN or Workgang's API.
- **Environment.** Only the restricted profile's variables, the CLI profile's `pass_env` and `env`, and
  `security.env` are passed in, by name (`--env NAME`), so their values never appear on a command line. `PATH`,
  `HOME` and the Windows variables come from the image, not from your machine.
- **User and privileges.** The container runs as your user id (Docker: `--user uid:gid`; rootless Podman:
  `--userns keep-id`; rootless Docker: the container's root, which is mapped to you), with every Linux capability
  dropped, `no-new-privileges`, and at most 4096 processes.
- **Clean-up.** Containers run with `--rm` and a `workgang.task=<id>` label. When a run is cancelled (timeout,
  take-over, cancel), Workgang removes the container as well as stopping the client.
- **Gate commands and acceptance checks.** They run in a container of their own, with the same mounts, network
  setting and environment as the agent's (see [Gate commands and acceptance checks](#gate-commands-and-acceptance-checks)).
- **No silent fallback.** If the profile is asked for (as `security.profile`, or under `kinds` or `tasks`) and
  the sandbox can't run, Workgang stops at start-up with "sandboxed profile unavailable" and the reason. The task
  page and the API show a session as sandboxed only while a sandbox is actually confining it.

### What is not enforced

- **The network, by default.** `security.network` is on by default (T33). With it on, the container uses the
  runtime's default bridge network and can reach the internet and anything your machine can route to. On Docker
  Desktop (macOS) that includes services on your Mac through `host.docker.internal`, so Workgang's API may be
  reachable. Set `security.network = false` to cut the container off.
- **The shared git directory.** The agent can write objects and refs in it, so it can move other branches,
  including `main`, in the repository's refs. The merge gate still decides what Workgang lands, but a broken ref
  is possible. It cannot change the repository's `config` or `hooks`.
- **What you mount.** Anything in `read_paths` or `write_paths` is fully visible to the agent. Never mount your
  home folder, credentials or a runtime socket.
- **The image.** Workgang runs the image you name and does not check it. Its own files, and anything it has
  baked in, are visible to the agent.
- **Resource use.** There are no CPU, memory or disk limits other than the process limit.
- **The container runtime.** A container shares the host kernel (on Linux) or the Docker Desktop / Podman machine
  VM (on macOS). Its isolation is as strong as your runtime's: a kernel or runtime flaw can break it. Rootless
  Podman or rootless Docker limit the damage of such a flaw to your own user.
- **Claude sessions.** The Claude backend can't run sandboxed yet, so a task it would run under `sandboxed` is
  refused with an "unsupported" error (and `workgang doctor` warns). Use an agent CLI profile for sandboxed tasks,
  or set those task kinds to `restricted`.
- **Native Windows.** There is no sandbox on native Windows in this version. Use `restricted` there.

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

    [agents.codex]
    type = "cli"
    preset = "codex"
    pass_env = ["OPENAI_API_KEY"]
    # sandboxed_command = [...]  # optional: a different command inside the container (default: `command`)
    ```

    An agent that needs the network to reach its model provider needs `security.network = true`.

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
