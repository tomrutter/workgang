# Installation

## Prerequisites

- **Git** (on Windows, [Git for Windows](https://gitforwindows.org/))
- **Python 3.11 or newer**
- **[Claude Code](https://docs.claude.com/en/docs/claude-code)**, with `claude` on your PATH
- **An Anthropic API key** in `ANTHROPIC_API_KEY`, or one of the other [authentication modes](configuration.md#authentication)
- **Node.js 20.19 or newer**, only if you install from source

Workgang is developed on native Windows and tested on Windows and Linux in CI. macOS works too.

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
