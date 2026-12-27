# Project context

Workgang orchestrates Claude Code (and other agent CLI) sessions over a task graph: one git worktree per
task, a central inbox for the user, a merge gate, a ledger with caps and a local web UI. This repository
is Workgang itself, managed by Workgang.

- Read `CLAUDE.md` at the repo root first: layout, engine rules, Windows-friendliness, tests.
- Python package in `src/workgang`; React/Vite UI in `frontend/` (built into `src/workgang/static/`).
- `models.TRANSITIONS` is the only source of legal status changes; extend it rather than bypass it.
- New engine behaviour needs a fake-runner test in `tests/test_engine.py`. `python -m pytest -q` must pass.
- User-visible changes go in `docs/` and in a towncrier fragment `changelog.d/<task>.<type>.md` (see its README); never edit `CHANGELOG.md` directly.
- `.workgang/` formats are versioned from the "schema versions" task onwards: changing a spec format means
  adding a migration.
- The current roadmap (goal G1) comes from the external 0.1.0 review: reliability and verifiable
  completion first, new UI features last.
