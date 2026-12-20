# Platform support

What is tested where. "CI" means a GitHub Actions job runs it on every pull request and push to `main`; each row names
the job and the tests behind it. Anything not named here is **untested**: it may work, but nothing checks it.

## What runs in CI

| Job | Operating systems | Python | What it runs |
|---|---|---|---|
| `test` in [`ci.yml`](https://github.com/tomrutter/workgang/blob/main/.github/workflows/ci.yml) | Windows (`windows-latest`), Linux (`ubuntu-latest`), macOS (`macos-latest`, Apple silicon) | 3.11, 3.12, 3.15 | the whole unit and integration suite (`pytest -q -n auto`) |
| `e2e` in [`e2e.yml`](https://github.com/tomrutter/workgang/blob/main/.github/workflows/e2e.yml) | Windows, Linux, macOS | 3.12 | the end-to-end demonstrations (`-m e2e`): real `workgang` processes, the fake agent, a real repository and remote |
| `smoke` in [`action-smoke.yml`](https://github.com/tomrutter/workgang/blob/main/.github/workflows/action-smoke.yml) | Linux, Windows | the runner's | the GitHub Action across two runs, state kept between them |
| `frontend`, `build` in `ci.yml` | Linux | 3.12 | UI type check and build; the wheel |

Python 3.13 and 3.14 sit between versions CI runs but aren't run themselves. **Intel Macs are not in CI** (GitHub's
`macos-latest` is Apple silicon); nothing Mac-specific in Workgang depends on the CPU, apart from the Rosetta check in
`workgang doctor`. Workgang hasn't yet been tried by hand on a real Mac (task T81).

## Feature by feature

| Feature | Windows | macOS | Linux | Behind it |
|---|---|---|---|---|
| Scheduling, sessions, merge gate, rollback | CI | CI | CI | `tests/test_engine.py`, `test_merge_ops.py`, `test_rollback.py`, `test_integration_gate.py` (`test`); the demonstrations (`e2e`) |
| Crash recovery (merges, integration, SQLite, auth, rate limits, network) | CI | CI | CI | `tests/test_recovery.py`, `test_recovery_runtime.py` (`test`); `tests/e2e/test_demo_crash.py` (`e2e`) |
| Data commands, retention, state snapshots | CI | CI | CI | `tests/test_data_commands.py`, `test_statesnap.py` (`test`) |
| Path handling (symlinked temp folders, case-insensitive and NFD file names) | CI | CI | CI | `tests/test_platform_paths.py`. The `/private/tmp` and APFS case tests run only on macOS; the directory-symlink test is skipped on Windows (it needs extra privileges) |
| Stopping whole process trees (gate, checks, agent CLIs) | CI (timeouts only) | CI | CI | `tests/test_platform_processes.py`. On Windows only the gate and check timeouts run (`taskkill`); the CLI-agent interrupt and own-group tests are POSIX only |
| Open-file and path-length limits | n/a | CI | CI | `test_raise_nofile_*`, `test_doctor_*` in `tests/test_platform_processes.py` |
| Terminal take-over | **untested** (ConPTY) | CI | CI | `test_pty_*` in `tests/test_platform_processes.py` (POSIX pty, skipped on Windows); `test_takeover_terminal_*` in `tests/test_server.py` checks the API with a stand-in terminal on every OS |
| Desktop notifications | **untested** | command only | **untested** | `test_osascript_gets_text_as_data_never_as_script` in `tests/test_doctor_macos.py` checks the `osascript` command and that text can't run as script, on every OS; nothing checks that a notification appears. The Windows toast and Linux `notify-send` paths have no test |
| `workgang doctor` macOS checks | CI (simulated) | CI | CI (simulated) | `tests/test_doctor_macos.py`: every probe is injected, so it runs on all three |
| Restricted security profile | CI | CI | CI | `tests/test_permissions.py`, `test_profiles.py` (`test`) |
| Sandboxed profile | not built | not built | not built | tasks T36 (container) and T79 (macOS) |
| Pull-request landing (`git.land = "pr"`) | CI (fake `gh`) | CI (fake `gh`) | CI (fake `gh`) | `tests/test_engine.py`, `test_recovery.py`, `test_ci.py` with a fake `gh`; `tests/e2e/fake_gh.py` in the demonstrations. The real `gh` CLI against github.com is **untested** in CI |
| GitHub Action | CI | **untested** | CI | `smoke` in `action-smoke.yml` |
| Other agent CLIs (`type = "cli"` profiles) | CI (stand-in CLI) | CI (stand-in CLI) | CI (stand-in CLI) | `tests/test_integrations.py` with a scripted stand-in; real Codex, Gemini or Aider binaries are **untested** |
| Claude Agent SDK backend | CI (contract) | CI (contract) | CI (contract) | `tests/test_sdk_contract.py`, `test_backend_contract.py`, `test_claude_runner.py`; `sdk-canary.yml` checks the newest SDK release. A live session against the API is **untested** in CI |
| Web UI and phone access | CI (API) | CI (API) | CI (API) | `tests/test_server.py`, `test_webauth.py`, `test_devices.py`, `test_lan.py`; browser tests in `tests/phone.py` run only where Chromium for Playwright is installed |

## Reporting a platform problem

Run `workgang doctor` and include its output, your OS version and `python --version` in the issue. If something in
this table marked **untested** works for you (or doesn't), that's worth an issue too.
