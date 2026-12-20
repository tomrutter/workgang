# Installation

## Prerequisites

- **Git** (on Windows, [Git for Windows](https://gitforwindows.org/))
- **Python 3.11 or newer**
- **[Claude Code](https://docs.claude.com/en/docs/claude-code)**, with `claude` on your PATH
- **An Anthropic API key** in `ANTHROPIC_API_KEY`, or one of the other [authentication modes](configuration.md#authentication)
- **Node.js 20.19 or newer**, only if you install from source

Workgang is developed on native Windows. CI runs the test suite on Windows, macOS (Apple silicon) and Linux with Python 3.11, 3.12 and the newest release, and the end-to-end demonstrations on all three with Python 3.12. [Platform support](platforms.md) lists what is tested where, feature by feature, and what isn't.

## macOS

Workgang runs natively on macOS 13 or newer, on Apple silicon and Intel.

1. **Git.** The Xcode Command Line Tools include it (`xcode-select --install`). Homebrew's (`brew install git`) works too. Workgang needs git 2.30 or newer.
2. **Python and Workgang.** The simplest way is uv, which fetches a matching Python for you:

    ```bash
    brew install uv            # or: curl -LsSf https://astral.sh/uv/install.sh | sh
    uv tool install workgang
    ```

    With Homebrew's Python instead: `brew install python pipx`, then `pipx install workgang`. On Apple silicon, use an arm64 Python. An x86_64 Python under Rosetta works, but it is slower, and `workgang doctor` says when that is the case.
3. **Claude Code**, installed as its docs describe, so `claude` is on your PATH.

If you start Workgang from something other than a terminal (a launcher, an IDE task or a login item), its PATH may lack `/opt/homebrew/bin` or `~/.local/bin`. `workgang doctor` notices when `claude` or another agent CLI is installed but not on PATH, and names the setting to fix (`claude.cli_path`, or the agent profile's `command`).

Desktop notifications (`notify.desktop = true`) use the built-in `osascript`. The first one may ask for permission under System Settings > Notifications.

## From PyPI (recommended)

Workgang is on [PyPI](https://pypi.org/project/workgang/), with the web UI already built, so you don't need Node.js:

=== "uv (recommended)"

    ```powershell
    uv tool install workgang
    ```

=== "pipx"

    ```powershell
    pipx install workgang
    ```

=== "pip"

    ```powershell
    pip install workgang
    ```

`uv tool` and `pipx` give Workgang its own environment and put `workgang` on your PATH, which keeps it out of your projects' environments. Check it worked with `workgang --version`.

To upgrade, run `uv tool upgrade workgang`, `pipx upgrade workgang` or `pip install -U workgang`. If you don't have uv yet, see [installing uv](https://docs.astral.sh/uv/getting-started/installation/).

Each [GitHub release](https://github.com/tomrutter/workgang/releases) also has the same wheel attached, if you'd rather install from a file.

## From source

```powershell
git clone https://github.com/tomrutter/workgang
cd workgang
python scripts/build_frontend.py     # npm ci, then npm run build
pip install -e .                     # or: uv tool install --editable .
```

CI also builds a wheel with the UI included on every push. You can download it from the latest run's `workgang-wheel` artifact.

## Upgrading a source install

After a `git pull`, run the build script again. It reinstalls the UI dependencies only when `package.json` or `package-lock.json` changed, rebuilds only when the UI sources changed, and does nothing otherwise, so it is safe to run every time. If `pyproject.toml` changed, also run `pip install -e .`.

```powershell
git pull
python scripts/build_frontend.py     # --check: only report whether the UI is out of date; --force: redo everything
```

## Check it works

```powershell
workgang demo --open
```

The demo sets up a throwaway repo and uses a scripted fake runner, so it spends no tokens. In a real project, `workgang doctor` checks that git, Claude Code, your authentication, the gate commands and the UI are ready, and says how to fix anything that isn't. Next: [Getting started](getting-started.md).
