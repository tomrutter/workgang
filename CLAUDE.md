# Working on Workgang

- Python package in `src/workgang`; React/Vite UI in `frontend/`, built into `src/workgang/static/`. Install and build the UI with `python scripts/build_frontend.py` (idempotent; `--check` says whether it is stale). `vite.config.ts` keeps `emptyOutDir: false` on purpose, because the folder holds tracked placeholders.
- `engine.py` is the heart: scheduling, session results, merge gate, human responses, take-over and rollback. `models.TRANSITIONS` is the single source of truth for legal status changes; extend it rather than bypassing `Store.update_task`.
- Agent backends implement `runner.protocol.AgentBackend` (sessions, normalised events, a `Host` for answers). `ClaudeBackend` uses the Claude Agent SDK; `FakeBackend` is scripted by `fake:` lines in task bodies and drives every engine test; `runner/__init__.py` is the registry. The old `Runner` classes remain as adapters for one release. New engine behaviour needs a fake-runner test in `tests/test_engine.py`.
- Integrations sit beside the engine: `github.py` (pull-request landing through the `gh` CLI; tests inject a fake as `Engine.github`), `notify.py` (webhook and desktop notifications), `doctor.py` (`workgang doctor`), and `runner/cli.py` (other agent CLIs, reporting through `WORKGANG-RESULT:` lines).
- All git access goes through `gitops.Git` (subprocess, Windows-safe). Merges and commits on main happen under `Engine.merge_lock`.
- Keep it native-Windows friendly: no POSIX-only calls outside `pty_bridge.py`'s non-Windows branch, `newline="\n"` when writing repo files, retries around worktree removal.
- Changelog entries go in `changelog.d/<task>.<type>.md` towncrier fragments (see its README), never straight into `CHANGELOG.md`.
- Run `python -m pytest -q` before committing.

Project context lives in `.workgang/context/` (global.md, standing.md, decisions.md). Sessions started by Workgang already have the relevant parts in their briefing and shouldn't re-read these files; in a session you started yourself, read them first.
