# Contributing to Workgang

Thanks for your interest. Bug reports, documentation fixes and pull requests are all welcome.

## Before you start

- **Bugs:** open an issue with the [bug report form](https://github.com/tomrutter/workgang/issues/new?template=bug_report.yml). The output of `workgang --version`, your OS and the relevant part of the server log help a lot.
- **Ideas and features:** open an issue or a discussion first, so we can agree on the shape before you write code. Workgang deliberately stays small; the [design decisions](docs/PLAN.md) explain what it is and isn't trying to be.
- **Security issues:** don't open a public issue. See [SECURITY.md](SECURITY.md).

## Development setup

You need Python 3.11+, Node.js 20.19+ and Git.

```powershell
git clone https://github.com/tomrutter/workgang
cd workgang
pip install -e ".[dev]"
python scripts/build_frontend.py --typecheck   # install, build and type-check the UI, as CI does
python -m pytest -q -n auto                    # engine tests use the fake runner; no API key needed
```

For UI work, run the backend and Vite's dev server side by side:

```powershell
workgang demo                 # or: workgang serve --repo <a test repo> --fake
cd frontend; npm run dev     # Vite on :5173, proxied to workgang serve on :8765
```

`npm run build` writes into `src/workgang/static/` and removes only its own output (`index.html`, `assets/`). The tracked `.gitkeep` and `fallback.html` in that folder stay, which is why `vite.config.ts` keeps `emptyOutDir: false`.

## Documentation and website

The pages in `docs/` are both the documentation on GitHub and the website, built with [Zensical](https://zensical.org/). `docs/index.md` is the landing page, `zensical.toml` holds the navigation and theme, and `docs/assets/stylesheets/workgang.css` gives the site the app's look. To preview your changes:

```powershell
pip install "zensical>=0.1.6,<0.2"
zensical serve                 # http://127.0.0.1:8000, reloads as you edit
```

When you add a page, add it to `nav` in `zensical.toml`. The [Website workflow](.github/workflows/docs.yml) checks that the site builds on every pull request and publishes it to GitHub Pages from main.

## Where things live

| Path | What |
|---|---|
| `src/workgang/engine.py` | The heart: scheduling, session results, merge gate, human responses, take-over and rollback |
| `src/workgang/models.py` | Data model. `TRANSITIONS` is the single source of truth for legal status changes |
| `src/workgang/store.py` | SQLite state; status changes go through `Store.update_task` |
| `src/workgang/runner/` | `ClaudeRunner` (Claude Agent SDK) and `FakeRunner` (scripted by `fake:` lines in task bodies) |
| `src/workgang/gitops.py` | All git access, via subprocess |
| `src/workgang/server.py` | Starlette API, WebSockets and the terminal bridge |
| `frontend/` | React/Vite UI |
| `tests/` | pytest suite; `test_engine.py` drives the engine with the fake runner |

## Guidelines

- **Tests.** New engine behaviour needs a fake-runner test in `tests/test_engine.py`. Run `python -m pytest -q` before you push; CI runs it on Windows and Linux.
- **Status changes.** Extend `models.TRANSITIONS` rather than bypassing `Store.update_task`.
- **Git.** Go through `gitops.Git`. Merges and commits on main happen under `Engine.merge_lock`.
- **Windows first.** No POSIX-only calls outside `pty_bridge.py`'s non-Windows branch. Write repo files with `newline="\n"`. Retry around worktree removal.
- **The Claude Code plugin** in `src/workgang/claude_plugin/` (skills) and `src/workgang/mcp_server.py` (its MCP server) describe and wrap the data model, CLI and HTTP API. When you change statuses, transitions, task actions or API routes, update them too; `tests/test_skills.py` and `tests/test_mcp_server.py` catch most drift.
- **The SDK pin.** Don't bump `claude-agent-sdk` unless the weekly SDK canary is green on the new version; see [Configuration](docs/configuration.md#the-claude-agent-sdk-pin).
- **Docs.** If you change behaviour a user can see, update the relevant page in `docs/` and add a changelog fragment: a small file in [changelog.d/](changelog.d/README.md) named `<task>.<type>.md` (for example `T47.added.md`, or `+topic.fixed.md` without a task) holding the entry text. Don't edit `CHANGELOG.md` directly: [towncrier](https://towncrier.readthedocs.io/) collects the fragments at release time, and separate files keep pull requests from conflicting. Link between docs pages with relative links, and to files outside `docs/` with full GitHub URLs, so the links work on both GitHub and the website.
- **Scope.** Keep pull requests focused on one change. Smaller is easier to review.

## Pull requests

1. Fork the repo and create a branch from `main`.
2. Make your change, with tests and docs.
3. Run `python -m pytest -q` and, for UI changes, `python scripts/build_frontend.py --typecheck`.
4. Open a pull request and fill in the template.

By contributing, you agree that your contributions are licensed under the project's [MIT License](LICENSE).

## Releasing (maintainers)

1. Run `towncrier build --version X.Y.Z --yes` (from the dev extra), which collects every fragment in `changelog.d/` under a new version heading in `CHANGELOG.md` and deletes the fragments, and set the same version in `pyproject.toml`, `src/workgang/__init__.py` and the Claude Code plugin's `src/workgang/claude_plugin/.claude-plugin/plugin.json` and `.mcp.json` (plugin users only get updates when it changes; tests check they match), plus the optional GitHub Action's default `workgang-version` in `action.yml` and the `uses: tomrutter/workgang@v…` line in `docs/examples/workgang-workflow.yml` (also tested).
2. Commit, then tag and push: `git tag v0.2.0 && git push origin v0.2.0`.
3. The [release workflow](.github/workflows/release.yml) checks that the tag matches the package version, runs the tests, builds the wheel with the UI included, publishes a GitHub release with the changelog section as its notes, and uploads the wheel to [PyPI](https://pypi.org/project/workgang/).

PyPI uploads use [trusted publishing](https://docs.pypi.org/trusted-publishers/), so no API token is stored in the repository. They run only in `tomrutter/workgang`, through the `pypi` environment. To try a release first, run the Release workflow by hand (Actions > Release > Run workflow), which uploads the current version to [TestPyPI](https://test.pypi.org/project/workgang/) through the `testpypi` environment. PyPI never accepts the same version twice, so bump the version if a release needs redoing.
