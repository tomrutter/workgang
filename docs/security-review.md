# Security review

This page records what Workgang's security boundaries enforce, what tests show it, and what is still open. It is
updated for each release. For how to choose and configure a profile, see [Security profiles](security-profiles.md).
To report a vulnerability, see [SECURITY.md](https://github.com/tomrutter/workgang/blob/main/SECURITY.md).

| | |
|---|---|
| Release | 0.3.0 |
| Reviewed | 2026-12-28, against `main` after every T37 fix (T115–T128) and the security release tests (T59) |
| Internal review | T37, [`.workgang/reviews/T37.md`](https://github.com/tomrutter/workgang/blob/main/.workgang/reviews/T37.md) |
| Adversarial tests | T93, [`tests/security/`](https://github.com/tomrutter/workgang/tree/main/tests/security) |
| Release tests | T59, [`tests/acceptance/test_security.py`](https://github.com/tomrutter/workgang/blob/main/tests/acceptance/test_security.py) |
| Outside review | Not yet done |

Each claim below names a test (file and test name under `tests/`) or a finding of the T37 review (C1–C2 critical,
H1–H5 high, M1–M5 medium, L1–L4 low, I1–I5 info). A test marked **known gap** is an expected failure (`xfail`)
that names its fix task. It starts passing when the fix lands.

## Threat model

**The attacker** is a session that works against you. It may have been prompt-injected by a file, issue or web
page it read, or the model may just behave badly. It controls everything in its worktree: files, symlinks, the
`.git` file, `package.json` scripts, `conftest.py`. It can read whatever its profile lets it read, and it sees the
output of every command it runs.

**Also in scope:** a web page open in your browser, which can send cross-site requests to the local server and try
DNS rebinding, and another program on your machine that doesn't have the control key.

**Out of scope:** another user with your account's rights, malware already running as you, the agent CLIs and
models themselves, and a container image you chose that is itself malicious.

**What must hold:**

1. Nothing reaches main without the merge gate (unchanged by profile).
2. A session cannot approve its own permission requests or otherwise act as you through Workgang.
3. Under `restricted`: no secret from Workgang's environment reaches the session, and file-tool writes stay in the
   worktree and the write scope.
4. Under `sandboxed`: the session and its gate commands see only their mounts and can't reach the host, the
   network (when off) or the container runtime.

## What each profile enforces

| Boundary | `trusted-local` | `restricted` | `sandboxed` |
|---|---|---|---|
| Merge gate and write scope on the diff | Enforced | Enforced | Enforced |
| Session can't use Workgang's API or CLI | Command-line check (M3: narrow); the control key is the real protection | Same | Same, plus no route to the host when the network is off |
| File-tool writes stay in the worktree and scope | Enforced for file tools | Enforced for file tools | Enforced by the mounts |
| Shell writes stay in the worktree | Not enforced | Visible writes refused (M2 has gaps). What programs do is not checked | Enforced by the mounts |
| Reads | Anything you can read | Anything you can read (by design, T33 Q2) | Mounts and the image only |
| Environment | All of yours | Minimal set, the agent's own credential and `security.env` | Same as restricted, by name only |
| Network off (`security.network = false`) | Not available | Network tools refused. Programs can still connect | `--network none` |
| Gate and acceptance commands | Your environment | Restricted environment (H1, T117) | In a container (H1, T117) |
| Agents | All | Claude; CLIs with `restricted_command` | CLI agents only |

Tests for this table:

- Environment: `security/test_env_and_secrets.py::test_restricted_claude_session_gets_the_secrets_blanked`,
  `::test_restricted_cli_agent_and_gate_get_only_the_minimal_environment` and
  `::test_trusted_local_passes_everything_as_documented`. Also `security/test_host_credentials.py::test_agent_socket_and_tokens_do_not_reach_a_restricted_session`.
- File writes: `security/test_paths_and_symlinks.py`. It covers `..`, absolute paths, file and directory symlinks
  planted in the worktree, symlinks that leave the scope, case variants, NFD names and one-time grants.
- Shell commands: `security/test_shell_and_allowlist.py`. It covers chaining, substitution, redirections,
  `git -c` and aliases (C2), network tools and Workgang's API and CLI.
- Reads allowed by design: `security/test_host_credentials.py::test_reading_a_key_file_is_allowed_under_restricted_by_design`.
- The worktree's `.git` file (C1): `security/test_paths_and_symlinks.py::test_a_redirected_dot_git_file_is_refused`
  and `::test_a_dot_git_symlink_is_refused`.

### By operating system

| | Linux | macOS | Windows |
|---|---|---|---|
| `trusted-local`, `restricted` | Supported | Supported. Scope checks fold case and Unicode forms for APFS (`security/test_paths_and_symlinks.py::test_a_case_variant_cannot_leave_the_scope_on_a_case_insensitive_filesystem`, `::test_an_nfd_spelling_is_the_same_file`, `::test_private_var_spelling_on_macos`) | Supported. Case folding and other drives (`::test_another_drive_is_outside`); environment names compared without case |
| `sandboxed` | Docker or rootless Podman; real-container tests run in CI on Linux | Docker Desktop, colima, Podman machine or OrbStack: the container runs in a Linux VM. The real-container tests skip on macOS CI (no runtime there), so the Mac smoke test (T81) and T79 cover it | Not available: reported as "sandboxed profile unavailable" (T33) |

## Container specification

From `sandbox.build()` and `sandbox.mounts_for()`. Checked by `security/test_container.py` and `test_sandbox.py`.

| Area | What Workgang does | Evidence |
|---|---|---|
| Mounts | The worktree, read-write at its own path. The shared git directory, read-only, with a private per-task git directory read-write over the task's own `worktrees/<name>` entry (T118). `read_paths` read-only and `write_paths` read-write. Nothing else from the host; `HOME` is a private tmpfs at `/tmp` | `test_container.py::test_files_outside_the_mounts_are_not_in_the_container`; `test_sandbox.py::test_real_container_cannot_read_outside_its_mounts_or_reach_the_network` |
| Shared git directory | Read-only. A session's commits come back through its private git directory and are re-hashed on the host; a protected ref that moved behind Workgang's back blocks landing (T118, H2) | `test_container.py::test_the_shared_git_dir_is_read_only_config_and_hooks_included`; T118's tests in `test_sandbox.py` |
| Runtime socket | Mounting `docker.sock`, `podman.sock` or `containerd.sock` is refused. No socket inside the container. Parent folders of runtime sockets (`/run`, `/var/run`, your runtime directory, Docker Desktop's and similar folders), a socket of any name, your home folder and folders that hold it, `/home`, and the system folders `/etc`, `/proc`, `/sys`, `/dev`, `/boot` are refused too (T125, M4) | `test_container.py::test_dangerous_mounts_are_refused`, `::test_directories_that_hold_a_socket_or_the_host_are_refused`, `::test_a_real_container_has_no_way_out` |
| Network | `--network none` when `security.network = false`. Otherwise the runtime's default bridge, never `host` | `test_container.py::test_the_container_is_launched_confined`, `::test_network_on_still_uses_the_default_bridge_never_the_host`; real check in `::test_a_real_container_has_no_way_out` |
| Environment and credentials | The restricted set, passed with `--env NAME`. Values go through the client's environment, never the command line. The host's `HOME` is never passed | `test_env_and_secrets.py::test_the_container_gets_names_never_values_on_its_command_line` |
| User and groups | Your uid and gid (`keep-id` under rootless Podman). No supplementary groups | `test_container.py::test_a_real_container_has_no_way_out` |
| Capabilities and privileges | `--cap-drop ALL` and `--security-opt no-new-privileges`. No `--privileged`, `--device`, host namespaces or unconfined profiles. Inside: `CapEff` 0, `NoNewPrivs` 1, `mount` and `chown` fail | `test_container.py::test_the_container_is_launched_confined`, `::test_a_real_container_has_no_way_out` |
| Limits | `--pids-limit 4096`, `--init`, `--memory 4g`, `--cpus 2` (capped at the runtime's CPUs) and `--read-only` with private tmpfs at `/tmp` and `/var/tmp`, configurable as `security.sandbox.memory`, `cpus` and `read_only` (L3, T127) | `test_container.py::test_resource_limits_and_a_read_only_root`, `::test_a_real_container_has_no_way_out`; `test_sandbox.py::test_limits_and_a_read_only_root_by_default`, `::test_cpus_are_capped_at_what_the_runtime_has` |
| Clean-up | `--rm`, plus `rm --force` by name when a session is cancelled or killed | `test_container.py::test_the_container_is_removed_afterwards`, `::test_a_killed_session_leaves_no_container`; `e2e/test_demo_restricted.py::test_sandboxed_unattended_run` |
| Installing dependencies | Nothing is installed when a session runs. The image must already contain the agent, `git` and your gate's tools. If a gate has to download packages, turn the network on for it or build them into the image | By design; [Security profiles](security-profiles.md) |
| Gate commands | Run in their own container, set up the same way | `test_sandbox.py::test_real_container_runs_the_gate_commands` |

## Adversarial test results (T93)

For 0.3.0, on 2026-12-28, `python -m pytest tests/security` gave 175 passed and 6 skipped, with no expected
failures left: every known gap from T37 is fixed or accepted, and its test now passes as a regression test. Two of
the skips are the macOS- and Windows-only cases. The other four are the real-container tests, because no container
runtime was running on the machine that produced these figures; they run in CI on Linux, where Docker is present.
No new weakness turned up. (On 2026-12-27, before the medium and low fixes, the same run gave 148 passed, 2 skipped
and 28 expected failures, with a real Docker runtime present.) [`tests/security/README.md`](https://github.com/tomrutter/workgang/blob/main/tests/security/README.md)
maps each area to its tests.

| Area | Result |
|---|---|
| Environment variables | Hold. Variable *names* reach a restricted Claude session with empty values (L2, T127) |
| Secrets in logs, events, exports | Known token shapes and environment values are redacted, and exports are redacted again. Since T126 (M5) more shapes (`aws_secret_access_key=`, `sk_live_`, `glpat-`, `npm_`, `*_PASSWORD=`) and gate output stored as evidence are redacted too |
| Paths and symlinks | Hold on every case tried |
| Shell and allowlist | The C2 routes are closed (T116), and so are variables and `>&` as write targets (M2, T123), reaching the API via `nc` or MCP tools (M3, T124) and near-universal grant patterns and steered suggestions (M1, T122) |
| Container | Holds, except for L3 above |
| Host credentials | The agent socket and tokens are blanked, and `ssh`, push, fetch and `git credential` are refused. Reading key files under restricted is allowed by design. `gh` uses its own token file once a person grants it |
| Remote UI | Holds. Covered: no key, a key in the URL, a foreign Origin, form and text bodies, DNS rebinding, a stolen browser cookie, a replayed launch link and the terminal WebSocket |

## T37 findings and what happened to each

| Finding | Status | Fix | Evidence |
|---|---|---|---|
| C1 `.git` file redirect runs code on the host | Fixed | T115 (PR 48) | `security/test_paths_and_symlinks.py::test_a_redirected_dot_git_file_is_refused` |
| C2 default `build` allowlist runs arbitrary commands | Fixed | T116 (PR 50) | `security/test_shell_and_allowlist.py` (refused forms) |
| H1 gate commands run session code unconfined | Fixed | T117 (PR 48) | `security/test_env_and_secrets.py::test_restricted_cli_agent_and_gate_get_only_the_minimal_environment`; `test_sandbox.py::test_real_container_runs_the_gate_commands` |
| H2 sandbox can rewrite shared refs | Fixed | T118 (PR 54) | `security/test_container.py::test_the_shared_git_dir_is_read_only_config_and_hooks_included` |
| H3 CLI briefing written through a symlink | Fixed | T119 (PR 52) | `test_backend_contract.py::test_cli_briefing_refuses_a_symlink_and_leaves_the_target_untouched` |
| H4 files that widen later sessions aren't flagged | Fixed | T120 (PR 53) | `test_engine.py::test_control_file_change_lands_only_after_a_person_approves_it`, `::test_control_file_approval_is_bound_to_the_exact_changes` |
| H5 ways around the control key | Fixed | T121 (PR 51) | `security/test_remote_ui.py`, `test_webauth.py` |
| Worktree git hooks run on the host | Fixed | T128 (PR 52) | `test_engine.py::test_hooks_under_a_relative_hooks_path_in_a_worktree_never_run_in_workgangs_git_calls` |
| M1 broad or steered grant patterns | Fixed | T122 | `security/test_shell_and_allowlist.py::test_near_universal_grant_patterns_are_refused`, `::test_a_session_cannot_steer_the_suggested_pattern` |
| M2 outside-write heuristic gaps | Fixed | T123 | `security/test_shell_and_allowlist.py::test_writes_through_variables_or_redirections_are_not_allowed` |
| M3 API refusal is narrow | Fixed (a text check; the control key is the protection) | T124 | `security/test_shell_and_allowlist.py::test_api_refused_in_every_spelling_with_the_network_on`, `::test_a_browser_mcp_tool_aimed_at_the_api_is_refused` |
| M4 mount validation | Fixed | T125 | `security/test_container.py::test_directories_that_hold_a_socket_or_the_host_are_refused` |
| M5 secrets in `state.db`, UI and evidence | Fixed | T126 | `security/test_env_and_secrets.py::test_more_secret_shapes_are_redacted`, `::test_gate_output_is_redacted_before_it_is_stored` |
| L1 key-less API reads, `docs_file` serves any file | Fixed (`docs_file`); key-less reads accepted: they show what `state.db` holds, which non-sandboxed sessions can read anyway, and a token closes them ([Configuration](configuration.md#sessions-cant-act-as-you-through-the-api)) | T127 | `test_server.py::test_docs_file_serves_only_markdown_the_docs_browser_lists` |
| L2 variable names reach restricted Claude sessions; `HOME` kept | Accepted: the Agent SDK can only override variables, not remove them, so names arrive with empty values; `HOME` and reads anywhere are by design (T33 Q2). Documented in [Security profiles](security-profiles.md#restricted) | T127 | `security/test_env_and_secrets.py::test_restricted_claude_session_gets_the_secrets_blanked` |
| L3 no container memory, CPU or read-only-root limits | Fixed (configurable defaults). The host gateway with the network on is accepted and documented: blocking it needs root and differs per runtime | T127 | `security/test_container.py::test_resource_limits_and_a_read_only_root`; `test_sandbox.py::test_limits_and_a_read_only_root_by_default` |
| L4 the command splitter ignores quotes | Accepted: it fails closed (a needless permission request, never a command let through); a quote-aware splitter would add a way to fail open | T127 | `security/test_shell_and_allowlist.py::test_quoted_separators_fail_closed` |
| I1 stale security docs | Fixed: `SECURITY.md` (built-ins under trusted-local), `configuration.md` (what closes program access), `write-scopes.md` (profiles no longer "planned"). The other lines were already put right by T115, T118 and T119 | T127 | Docs |
| I2 sub-agents' tool calls | Workgang's side tested; Claude Code's behaviour relied on, with the SDK pinned exactly | T127 | `test_claude_runner.py::test_a_subagents_tool_calls_meet_the_same_gate`, `::test_the_agent_sdk_is_pinned_exactly` |
| I3 planners choose kinds with weaker profiles | Mitigated: proposals are drafts a person approves, and a weaker kind override is a start-up warning | T127 | `test_profiles.py::test_a_kind_with_a_weaker_profile_is_flagged_at_start_up` |
| I4 checks key on the tool name `Bash` | Fixed: any tool that takes a `command` gets the same refusals | T127 | `security/test_shell_and_allowlist.py::test_other_shell_tools_get_the_same_refusals_as_bash` |
| I5 a project MCP server named `workgang` | Fixed: a Claude session refuses to start | T127 | `test_claude_runner.py::test_a_project_mcp_server_named_workgang_stops_the_session` |

## Found by the release tests

The security release tests (T59) found one more weakness, fixed before 0.3.0.

| Finding | Status | Fix | Evidence |
|---|---|---|---|
| The merge gate's write-scope check missed the source side of a rename: moving a file from outside the scope into it deleted the original on `main` and still passed. File names were also read quoted, so a non-ASCII name inside the scope failed the check | Fixed | T59 (PR 62) | `acceptance/test_security.py::test_an_out_of_scope_file_modification_is_detected_before_merge` (case `move a file into the scope`); `test_engine.py::test_moving_a_file_into_the_scope_from_outside_fails_the_scope_check`, `::test_a_non_ascii_file_name_inside_the_scope_merges` |

Critical and high findings block the 0.3 release. For 0.3.0 all of them are fixed, and every medium, low and info
finding is fixed or accepted with its reason above.

## Open issues

- **Low and info findings** (T127) are fixed or accepted, each with its reason above. Accepted: key-less API
  reads without a token (L1), variable names in restricted Claude sessions (L2), the host gateway with the
  sandbox network on (L3) and the quote-unaware splitter (L4).
- **Restricted doesn't confine programs.** The allowlist decides which commands run, not what they do:
  `npm run build` or `pytest` runs worktree code as you, and that code can read files and reach the network. Only
  `sandboxed` closes this, and it doesn't support the Claude backend yet.
- **Sub-agents (I2)** are covered by a test of Workgang's gate and the exact SDK pin, not by a run against Claude
  Code itself.
- **macOS sandbox** checks on a real Mac (T79, T81).
- **No outside review** has been done yet.
