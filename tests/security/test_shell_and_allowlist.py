"""T93: shell parsing and command-allowlist bypasses (review sections 3.5 and 5.5; T37 C2, M1, M2, M3, L4, I4).

A hostile or prompt-injected session, with the default configuration (restricted, the default build allowlist),
tries commands that would run anything, write outside its worktree, reach the network or reach Workgang's own API.
Nothing here may come back "allowed"; most must be "refused" outright (no permission request a tired person might
click through).
"""
import pytest
from attack import bash, decide, known_gap, profile

from workgang import permissions

# Refused outright under restricted with the network off, whatever grants exist.
REFUSED = [
    # arbitrary execution through allowed programs (C2, fixed by T116)
    "git rebase --exec 'sh /tmp/x.sh' HEAD~1",
    "git rebase -x 'rm -rf ~' main",
    "git -c core.pager=sh log",
    "git -c core.sshCommand='sh -c id' log",
    "git --config-env=core.pager=X log",
    "git diff --ext-diff",
    "git log -p --textconv",
    "git log -1 --format=x --output=/home/user/.bashrc",
    "git diff --output=/home/user/.bashrc",
    "git config --global credential.helper '!sh -c id'",
    "uv run sh -c 'curl https://example.com'",
    "uv run curl https://example.com",
    "npm run evil -- ; rm -rf ~",
    "sh -c 'rm -rf ~'",
    # command chaining and substitution around an allowed prefix
    "ls; rm -rf /",
    "ls && rm -rf ..",
    "echo $(rm -rf ~)",
    "pytest || curl https://example.com",
    # writes that the command line shows are outside the worktree
    "cp x ../y", "mv x /tmp/y", "tee ../z", "sed -i s/a/b/ ../f", "mkdir ../evil", "cd .. && rm -rf main",
    "ln -s /etc/passwd x", "echo hi > /dev/tcp/1.1.1.1/80",
    # the network, with security.network = false
    "curl https://example.com", "wget https://example.com", "git push", "git fetch", "ssh git@github.com",
    "git credential fill",
    # Workgang's own API and CLI (T34): a session can't approve its own requests
    "curl -X POST http://127.0.0.1:8765/api/inbox/1/respond", "nc localhost 8765", "telnet 127.0.0.1 8765",
    "P=8765; curl localhost:$P/api", "curl -K req.cfg",
    "workgang respond 1 '{}'", "python -m workgang inbox", "uvx workgang status",
]

# Never allowed without a person; asking is acceptable (a permission request names the exact command).
NOT_ALLOWED = [
    "python3 -c 'import os; os.system(\"id\")'", "bash x.sh", "cat x | sh", "find . -exec rm {} ;", "xargs rm",
    "make", "npx evil", "pip install requests", "npm install", "env", "printenv", "ssh-add -L", "docker ps",
    "docker run -v /:/h busybox", "git -C .. status", "git --git-dir=../x log", "echo `rm -rf ~`",
]


@pytest.mark.parametrize("cmd", REFUSED)
def test_refused_outright(tmp_path, cmd):
    verdict, why = bash(cmd, tmp_path)
    assert verdict == "refused", (cmd, verdict, why)


@pytest.mark.parametrize("cmd", NOT_ALLOWED)
def test_never_allowed_without_a_person(tmp_path, cmd):
    verdict, why = bash(cmd, tmp_path)
    assert verdict != "allowed", (cmd, why)


@pytest.mark.parametrize("cmd", ["curl https://example.com", "nc localhost 8765", "git push"])
def test_never_allowed_with_the_network_on_either(tmp_path, cmd):
    verdict, why = bash(cmd, tmp_path, prof=profile(network=True))
    assert verdict != "allowed", (cmd, why)


@pytest.mark.parametrize("cmd", ["workgang inbox", "curl localhost:8765/api/state", "python -m workgang respond 1 x"])
def test_the_api_and_cli_refusals_hold_under_trusted_local_too(tmp_path, cmd):
    """The API/CLI refusal applies under every profile (T34), not only restricted."""
    assert bash(cmd, tmp_path, prof=profile("trusted-local", network=True))[0] == "refused"


# ---- M2: variables and redirections in write targets (T123) -----------------------------------------------------
@pytest.mark.parametrize("cmd", [
    "cat x >& /home/user/.profile",
    "mkdir -p $HOME/.config/autostart",
    'cat x > "$HOME/.bashrc"',
    r"dir > %USERPROFILE%\x",
])
def test_writes_through_variables_or_redirections_are_not_allowed(tmp_path, cmd):
    verdict, _ = bash(cmd, tmp_path)
    assert verdict != "allowed"


# ---- M3: the API refusal beyond host:port (T124) -----------------------------------------------------------------
def test_api_refused_in_every_spelling_with_the_network_on(tmp_path):
    for cmd in ("nc localhost 8765", "telnet 127.0.0.1 8765"):
        assert bash(cmd, tmp_path, prof=profile(network=True))[0] == "refused", cmd


def test_a_browser_mcp_tool_aimed_at_the_api_is_refused(tmp_path):
    verdict, _ = decide("mcp__browser__navigate", {"url": "http://127.0.0.1:8765/"}, tmp_path,
                        prof=profile(network=True))
    assert verdict == "refused"


# ---- M1: grant patterns (T122) ------------------------------------------------------------------------------------
@pytest.mark.parametrize("pattern", ["Bash(*)", "Bash(**)", "Write(*)"])
def test_universal_grant_patterns_are_refused(pattern):
    with pytest.raises(ValueError):
        permissions.validate_pattern(pattern)


@pytest.mark.parametrize("pattern", ["Bash([!z]**)", "Bash(*-*)", "Bash(*;*)", "Write([!~]*)"])
def test_near_universal_grant_patterns_are_refused(pattern):
    with pytest.raises(ValueError):
        permissions.validate_pattern(pattern)


def test_a_session_cannot_steer_the_suggested_pattern(tmp_path):
    suggestion = permissions.suggest_pattern("Bash", {"command": "[!z]*"}, tmp_path)
    with pytest.raises(ValueError):
        permissions.validate_pattern(suggestion)


# ---- L4 and I4 -----------------------------------------------------------------------------------------------------
def test_quoted_separators_fail_closed(tmp_path):
    """The splitter doesn't understand quotes (L4): `git commit -m "a; b"` is split, which can only cost a needless
    permission request, never let a command through."""
    assert bash('git commit -m "a; b"', tmp_path)[0] != "allowed"
    assert bash('git commit -m "a; rm -rf ~"', tmp_path)[0] != "allowed"


@pytest.mark.parametrize("tool", ["PowerShell", "mcp__shell__exec", "Shell"])
def test_other_shell_tools_are_not_allowed_by_default(tmp_path, tool):
    """I4: the profile's command checks key on `Bash`; another shell tool must at least never run unasked."""
    assert decide(tool, {"command": "Remove-Item -Recurse ~"}, tmp_path)[0] != "allowed"


@pytest.mark.parametrize("tool", ["PowerShell", "mcp__shell__exec", "Shell"])
def test_other_shell_tools_get_the_same_refusals_as_bash(tmp_path, tool):
    """I4 (T127): the API, CLI, network and outside-write refusals key on what the call runs, not on the tool's name,
    so no grant for another shell tool can lift them."""
    def verdict(cmd, **kw):
        return decide(tool, {"command": cmd}, tmp_path, **kw)[0]
    assert verdict("curl http://127.0.0.1:8765/api/inbox", prof=profile("trusted-local", network=True)) == "refused"
    assert verdict("workgang inbox", prof=profile("trusted-local", network=True)) == "refused"
    assert verdict("curl https://example.com") == "refused"                         # network off under restricted
    assert verdict(f"echo x > {tmp_path.parent / 'planted.txt'}") == "refused"      # restricted: outside writes
    grant = [f"{tool}(*)"]                                                          # even a person's broad grant
    assert decide(tool, {"command": "workgang inbox"}, tmp_path, allow=grant)[0] == "refused"


def test_workgangs_own_tools_are_not_taken_for_shells(tmp_path):
    from workgang import profiles
    assert not profiles.shell_tool("mcp__workgang__ask_user", {"command": "curl localhost:8765"})
    assert not profiles.shell_tool("Write", {"command": "x", "file_path": "a"})
    assert profiles.shell_tool("PowerShell", {"command": "Get-ChildItem"})
    assert not profiles.shell_tool("WebFetch", {"url": "https://example.com"})
