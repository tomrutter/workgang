"""Security profiles (T34): restricted denies by default, and no session can reach Workgang's own API."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from conftest import run

from workgang import permissions, profiles
from workgang.config import DEFAULT_TOML, Config
from workgang.engine import Engine
from workgang.models import InboxType, Kind, Status, Task
from workgang.runner import Bridge, RunContext
from workgang.runner.fake import FakeRunner

RESTRICTED = '[security]\nprofile = "restricted"\n'


def cfg_at(tmp_path: Path, text: str) -> Config:
    (tmp_path / ".workgang").mkdir(exist_ok=True)
    (tmp_path / ".workgang" / "config.toml").write_text(text, encoding="utf-8")
    return Config.load(tmp_path)


# ---- configuration: names checked at start-up ----------------------------------------------------------
@pytest.mark.parametrize("text", [
    '[security]\nprofile = "paranoid"\n',
    '[security]\nprofile = "sandboxed"\n',          # no security.sandbox.image: unavailable (T36)
    '[security]\nprofile = "restricted"\n[security.kinds]\nbuild = "locked"\n',
    '[security]\nprofile = "restricted"\n[security.tasks]\nT3 = "nope"\n',
    '[security]\nenv = "DATABASE_URL"\n',
    '[security]\nenv = ["TOKEN=abc"]\n',
    '[security]\nnetwork = "off"\n',
])
def test_bad_security_settings_fail_at_start_up(tmp_path, text):
    with pytest.raises(ValueError):
        cfg_at(tmp_path, text)


def test_engine_refuses_to_start_with_an_unknown_profile(repo):
    (repo / ".workgang").mkdir()
    (repo / ".workgang" / "config.toml").write_text('[security]\nprofile = "restrictd"\n')
    with pytest.raises(ValueError, match="restrictd"):
        Engine(repo, runner=FakeRunner())


def test_missing_profile_means_trusted_local_with_a_warning(tmp_path, repo):
    cfg = Config.load(tmp_path)
    assert profiles.for_task(cfg).name == "trusted-local"
    assert any("security.profile" in w for w in cfg.warnings)
    assert not cfg_at(tmp_path, '[security]\nprofile = "trusted-local"\n').warnings
    e = Engine(repo, runner=FakeRunner())
    assert any("security.profile" in w for w in e.warnings)


def test_new_projects_are_restricted(tmp_path):
    cfg = cfg_at(tmp_path, DEFAULT_TOML)
    assert profiles.for_task(cfg).name == "restricted" and not cfg.warnings


def test_profile_per_kind_and_per_task(tmp_path):
    cfg = cfg_at(tmp_path, RESTRICTED + 'env = ["DATABASE_URL"]\nnetwork = false\n'
                 '[security.kinds]\nreview = "trusted-local"\n[security.tasks]\nT9 = "trusted-local"\n')
    build = Task(id="T1", plan_id="P1", title="x", kind=Kind.BUILD)
    p = profiles.for_task(cfg, build)
    assert p.name == "restricted" and not p.network and p.env == ("DATABASE_URL",)
    assert profiles.for_task(cfg, Task(id="T2", plan_id="P1", title="x", kind=Kind.REVIEW)).name == "trusted-local"
    assert profiles.for_task(cfg, Task(id="T9", plan_id="P1", title="x", kind=Kind.BUILD)).name == "trusted-local"
    assert profiles.SecurityProfile.from_dict(p.as_dict()) == p


# ---- environment ------------------------------------------------------------------------------------------
def test_restricted_env_passes_only_listed_names(monkeypatch):
    base = {"PATH": "/bin", "HOME": "/h", "AWS_SECRET_ACCESS_KEY": "x", "DATABASE_URL": "pg://", "GITHUB_TOKEN": "t"}
    r = profiles.SecurityProfile("restricted", env=("DATABASE_URL",))
    assert profiles.filtered_env(r, base=base) == {"PATH": "/bin", "HOME": "/h", "DATABASE_URL": "pg://"}
    assert profiles.blanked_env(r, base=base) == {"AWS_SECRET_ACCESS_KEY": "", "GITHUB_TOKEN": ""}
    trusted = profiles.SecurityProfile("trusted-local")
    assert profiles.filtered_env(trusted, base=base) == base and profiles.blanked_env(trusted, base=base) == {}


def test_claude_session_env_under_restricted(tmp_path, monkeypatch):
    from workgang.runner.claude import session_env
    from workgang.runner.protocol import SessionSpec
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("SOME_SECRET", "s")
    monkeypatch.setenv("DATABASE_URL", "pg://")
    cfg = cfg_at(tmp_path, RESTRICTED + 'env = ["DATABASE_URL"]\n')
    spec = SessionSpec(task_id="T1", cwd=tmp_path, message="", security=profiles.for_task(cfg).as_dict())
    env = session_env(cfg, spec)
    assert env["SOME_SECRET"] == "" and "ANTHROPIC_API_KEY" not in env and "DATABASE_URL" not in env
    assert "PATH" not in env                     # kept: not overridden
    assert session_env(Config.load(tmp_path / "other"), SessionSpec(task_id="T1", cwd=tmp_path, message="")) == {}


def test_cli_agent_needs_a_restricted_command_and_gets_a_filtered_env(tmp_path, monkeypatch):
    from workgang.runner.cli import CliRunner, cli_capabilities
    monkeypatch.setenv("SOME_SECRET", "s")
    monkeypatch.setenv("AGENT_KEY", "a")
    script = tmp_path / "agent.py"
    script.write_text("import json, os, sys\n"
                      "print(json.dumps({'argv': sys.argv[1:], 'env': sorted(os.environ)}))\n"
                      "print('WORKGANG-RESULT: done')\nprint('ok')\n", encoding="utf-8")
    cfg = cfg_at(tmp_path, RESTRICTED)
    task = Task(id="T1", plan_id="P1", title="x", kind=Kind.BUILD)

    def ctx() -> RunContext:
        return RunContext(task=task, cwd=tmp_path, message="m", session_id=None, allow=[], bridge=Bridge(),
                          config=cfg, emit=lambda *a: None, on_session=lambda s: None)

    plain = {"command": [sys.executable, str(script), "plain"]}
    assert "restricted" not in cli_capabilities(plain).security_profiles
    with pytest.raises(Exception, match="restricted"):
        run(CliRunner(plain, "plain").run(ctx()))
    prof = {**plain, "restricted_command": [sys.executable, str(script), "limited"], "pass_env": ["AGENT_KEY"]}
    assert "restricted" in cli_capabilities(prof).security_profiles
    c = ctx()
    events: list = []
    c.emit = lambda typ, d: events.append((typ, d))
    res = run(CliRunner(prof, "limited").run(c))
    assert not res.is_error and c.bridge.completed
    out = "\n".join(d.get("text", "") for typ, d in events if typ == "assistant")
    seen = json.loads(next(ln for ln in out.splitlines() if ln.startswith("{")))
    assert seen["argv"][0] == "limited"
    assert "AGENT_KEY" in seen["env"] and "SOME_SECRET" not in seen["env"]


# ---- command analysis ---------------------------------------------------------------------------------------
def test_outside_writes_heuristics(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    out = str(tmp_path / "elsewhere")
    for cmd in (f"echo x > {out}", f"cat a >> {out}/f", f"cp a.txt {out}", f"rm -rf {out}", f"mkdir -p {out}",
                f"git -C {out} commit -m x", f"cd {out}", "cd ..", f"tee {out} < a", f"touch ok && mv a {out}",
                "echo x > ~/.bashrc"):
        assert permissions.outside_writes(cmd, root), cmd
    for cmd in ("echo x > out.txt", "pytest -q 2>&1", "ls > /dev/null", "rm -rf build", f"cat {out}",
                f"git -C {out} log", "mkdir -p src/a && cd src", 'echo "$HOME" > notes.txt'):
        assert not permissions.outside_writes(cmd, root), cmd


def test_network_and_workgang_commands():
    for cmd in ("curl https://x", "ls && wget x", "git push origin main", "Invoke-WebRequest x", "/usr/bin/ssh h"):
        assert permissions.network_command(cmd), cmd
    for cmd in ("git status", "pytest -q", "echo curl"):
        assert not permissions.network_command(cmd), cmd
    for cmd in ("workgang inbox", "python -m workgang grants", "uv run workgang waive T1 c", "uvx workgang",
                "ls; /home/u/.venv/bin/workgang respond 3", "python3 -m workgang.cli serve"):
        assert permissions.runs_workgang(cmd), cmd
    for cmd in ("ls workgang", "cat src/workgang/cli.py", "python -m pytest tests/test_workgang.py"):
        assert not permissions.runs_workgang(cmd), cmd


def test_api_targets():
    p = profiles.SecurityProfile("trusted-local", api_port=8765)
    for text in ("curl -X POST http://127.0.0.1:8765/api/inbox/1/respond", "http://localhost:8765/api",
                 "python -c \"import http.client as h; h.HTTPConnection('127.0.0.1', 8765)\"",
                 "curl http://[::1]:8765/", "curl http://mybox.local:8765/api/grants"):
        assert profiles.targets_api(text, p), text
    for text in ("curl http://127.0.0.1:87650", "pytest -q", "python -m http.server 9000"):
        assert not profiles.targets_api(text, p), text


# ---- the tool routes ------------------------------------------------------------------------------------------
class _Host:
    """A stand-in for the engine's host: allows everything, as a too-generous grant would."""

    def __init__(self):
        self.asked = []

    def check_tool(self, tool, args):
        from workgang.runner.protocol import ToolDecision
        self.asked.append(tool)
        return ToolDecision(True, "granted")


def test_profile_refusals_come_before_the_allowlist_and_grants(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    inner = _Host()
    host = profiles.GuardedHost(inner, profiles.SecurityProfile("restricted", network=False), root)
    denied = [("Write", {"file_path": str(tmp_path / "x.py"), "content": ""}),
              ("Bash", {"command": f"echo x > {tmp_path / 'x'}"}),
              ("WebFetch", {"url": "https://example.com"}), ("WebSearch", {"query": "x"}),
              ("mcp__github__create_issue", {}), ("Bash", {"command": "curl https://example.com"}),
              ("Bash", {"command": "curl -d '{}' http://127.0.0.1:8765/api/inbox/1/respond"}),
              ("Bash", {"command": "workgang waive T1 tests --reason ok"})]
    for tool, args in denied:
        d = host.check_tool(tool, args)
        assert not d.allowed and d.request is None, (tool, args)
    assert inner.asked == []                                       # never reached the grants
    assert host.check_tool("ToolSearch", {}).allowed and inner.asked == []    # coordination built-in
    assert host.check_tool("Agent", {"prompt": "x"}).allowed and inner.asked == ["Task"]
    # trusted-local: only the API and CLI refusals apply
    trusted = profiles.GuardedHost(_Host(), profiles.SecurityProfile("trusted-local", network=False), root)
    assert trusted.check_tool("WebFetch", {"url": "https://example.com"}).allowed
    assert not trusted.check_tool("WebFetch", {"url": "http://localhost:8765/api/settings"}).allowed
    assert not trusted.check_tool("Bash", {"command": "curl -X POST localhost:8765/api/rollback"}).allowed


sdk = None


def _claude(tmp_path, monkeypatch, config_text):
    global sdk
    sdk = pytest.importorskip("claude_agent_sdk")
    from test_claude_runner import FakeClient
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(sdk, "ClaudeSDKClient", FakeClient)
    wt = tmp_path / "wt"
    wt.mkdir()
    cfg = cfg_at(tmp_path, config_text)
    task = Task(id="T1", plan_id="P1", title="x", kind=Kind.BUILD)
    ctx = RunContext(task=task, cwd=wt, message="go", session_id=None, allow=cfg.allow_list("build"),
                     bridge=Bridge(), config=cfg, emit=lambda *a: None, on_session=lambda s: None)
    return FakeClient, ctx, wt


def _result():
    from test_claude_runner import result_msg
    return result_msg()


def test_claude_hooks_and_can_use_tool_deny_paths_and_tools_under_restricted(tmp_path, monkeypatch):
    FakeClient, ctx, wt = _claude(tmp_path, monkeypatch, RESTRICTED + "network = false\n")
    ctx.authorize = lambda tool, args: (True, "grant #1")   # even a grant can't lift a profile refusal
    outside = str(tmp_path / "outside.py")
    seen = {}

    async def check(opts):
        gate = opts.hooks["PreToolUse"][0].hooks[0]
        cases = [("Write", {"file_path": outside, "content": ""}),
                 ("Bash", {"command": f"echo x > {outside}"}),
                 ("WebFetch", {"url": "https://example.com"}),
                 ("mcp__other__tool", {})]
        for name, args in cases:
            r = await gate({"tool_name": name, "tool_input": args}, "t", None)
            assert r["hookSpecificOutput"]["permissionDecision"] == "deny", name
            assert r["continue_"] is True                       # refused outright: no permission request
            c = await opts.can_use_tool(name, args, None)
            assert c.behavior == "deny", name
        # prompt-free built-ins go through Workgang's check too
        assert "hookSpecificOutput" not in await gate({"tool_name": "Read", "tool_input": {"file_path": "/etc/x"}},
                                                      "t", None)
        assert "hookSpecificOutput" not in await gate({"tool_name": "ToolSearch", "tool_input": {}}, "t", None)
        seen["ok"] = True
        assert opts.env["SOME_SECRET"] == ""

    monkeypatch.setenv("SOME_SECRET", "s")
    FakeClient.script = [[check, _result()]]
    from workgang.runner.claude import ClaudeRunner
    asyncio.run(ClaudeRunner().run(ctx))
    assert seen["ok"] and ctx.bridge.permission is None


def test_claude_restricted_checks_tools_claude_code_would_not_ask_about(tmp_path, monkeypatch):
    """Trusted-local leaves Claude Code's prompt-free built-ins to it; restricted checks them against the
    allowlist, so one that isn't listed is refused (deny by default)."""
    FakeClient, ctx, wt = _claude(tmp_path, monkeypatch, RESTRICTED)
    ctx.allow = [p for p in ctx.allow if p not in ("Glob", "Grep")]

    async def check(opts):
        gate = opts.hooks["PreToolUse"][0].hooks[0]
        r = await gate({"tool_name": "Glob", "tool_input": {"pattern": "**/*.py"}}, "t", None)
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny"
        c = await opts.can_use_tool("ListMcpResourcesTool", {}, None)
        assert c.behavior == "deny"

    FakeClient.script = [[check, _result()]]
    from workgang.runner.claude import ClaudeRunner
    asyncio.run(ClaudeRunner().run(ctx))
    assert ctx.bridge.permission["tool"] in ("Glob", "ListMcpResourcesTool")


def test_claude_trusted_local_refuses_the_workgang_api(tmp_path, monkeypatch):
    FakeClient, ctx, wt = _claude(tmp_path, monkeypatch, '[security]\nprofile = "trusted-local"\n')
    ctx.authorize = lambda tool, args: (True, "grant #1")
    cmd = {"command": "curl -X POST -H 'Content-Type: application/json' -d '{\"decision\":\"always\"}' "
                      "http://127.0.0.1:8765/api/inbox/4/respond"}

    async def check(opts):
        gate = opts.hooks["PreToolUse"][0].hooks[0]
        r = await gate({"tool_name": "Bash", "tool_input": cmd}, "t", None)
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert (await opts.can_use_tool("Bash", cmd, None)).behavior == "deny"
        assert "hookSpecificOutput" not in await gate({"tool_name": "Glob", "tool_input": {}}, "t", None)

    FakeClient.script = [[check, _result()]]
    from workgang.runner.claude import ClaudeRunner
    asyncio.run(ClaudeRunner().run(ctx))


def test_engine_fake_session_under_restricted(engine, repo, tmp_path):
    """Through the engine: the profile reaches the session spec, and a scripted session's refused calls are
    refused outright (no inbox item), while an allowlisted call still runs."""
    cfg = repo / ".workgang" / "config.toml"
    cfg.write_text(cfg.read_text() + RESTRICTED + "network = false\n")
    engine.config = Config.load(repo)
    g = engine.create_goal("Ship it", auto_plan=False)
    p = engine.create_plan(g.id, "Main plan", with_planner=False)
    outside = (tmp_path / "outside.txt").as_posix()
    body = "\n".join([
        'fake: tool WebFetch {"url": "https://example.com"}',
        f"fake: edit ../../{Path(outside).name} nope",
        f"fake: permission echo hi > {outside}",
        "fake: permission curl -X POST http://127.0.0.1:8765/api/inbox/1/respond",
        "fake: permission git status",
        "fake: write src/ok.py x = 1",
    ])
    t = engine.create_task(p.id, "Restricted", "build", body)
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    assert not [i for i in engine.store.inbox() if i.type == InboxType.PERMISSION]
    uses = [e["data"] for e in engine.store.events(t.id) if e["type"] == "tool_use"]
    assert sum(1 for u in uses if u.get("decision") == "denied") == 4
    assert any(u.get("decision") == "allowed" and "git status" in u.get("summary", "") for u in uses)
    assert not Path(outside).exists()


def test_backend_without_the_profile_is_refused(tmp_path):
    from workgang.runner.fake import FAKE_CAPABILITIES, FakeBackend
    from workgang.runner.protocol import SessionSpec, UnsupportedOperation
    b = FakeBackend(FAKE_CAPABILITIES.replace(security_profiles=frozenset({"trusted-local"})))
    spec = SessionSpec(task_id="T1", cwd=tmp_path, message="", security={"name": "restricted"})
    with pytest.raises(UnsupportedOperation, match="restricted"):
        run(b.start(spec, _Host()))


# ---- arbitrary-execution and write-anywhere forms of allowed commands (T116, security finding C2) -----------
# every route the T37 review confirmed, plus the neighbouring forms of the same tools
C2_ROUTES = [
    "git rebase --exec 'sh /tmp/x.sh' HEAD~1",
    "git rebase --exec='touch y' --root",
    "git rebase -x 'touch y' HEAD~1",
    "git rebase -ix'touch y' HEAD~1",
    "git rebase --exe 'touch y' HEAD~1",                 # git expands unambiguous abbreviations
    "git log -1 --format='x' --output=/home/user/.bashrc",
    "git diff --output=/home/user/.bashrc",
    "git show HEAD --output /tmp/x",
    "git -c core.pager='sh -c x' log",
    "git -c alias.x='!sh -c x' x",
    "git -c core.sshCommand='sh -c x' status",
    "git -c core.hooksPath=/tmp/hooks commit -m x",
    "git -c core.fsmonitor='sh -c x' status",
    "git -c filter.x.clean='sh -c x' add .",
    "git --config-env=core.pager=EVIL log",
    "git diff --ext-diff",
    "git fetch --upload-pack='sh -c x' origin",
    "git grep -Ovim x",
    "git config alias.x '!sh -c x'",
    "git submodule foreach 'sh -c x'",
    "GIT_PAGER='sh -c x' git log",
    "LD_PRELOAD=/tmp/x.so git status",
    "env GIT_EXTERNAL_DIFF=/tmp/x git diff",
    "npm run build --script-shell=/tmp/x",
    "uv run sh -c 'git rebase --exec x HEAD~1'",         # seen through the launcher
    "powershell -EncodedCommand ZQBjAGgAbwA=",           # can't be seen through: refused
]
LEGIT = ["git commit -m 'fix the parser'", "git rebase main", "uv run pytest", "uv run pytest -q tests",
         "git log --oneline", "git diff --text HEAD", "uv run python -m pytest", "python -m pytest -q",
         "uv run ruff check src", "npm run build", "git -c user.name=x commit -m y",
         "GIT_EDITOR=true git rebase --continue", "git status && pytest -q"]


@pytest.mark.parametrize("cmd", C2_ROUTES)
def test_restricted_refuses_arbitrary_execution_forms_before_any_grant(tmp_path, cmd):
    root = tmp_path / "wt"
    root.mkdir()
    inner = _Host()                       # allows everything, as a too-generous grant would
    host = profiles.GuardedHost(inner, profiles.SecurityProfile("restricted"), root)
    d = host.check_tool("Bash", {"command": cmd})
    assert not d.allowed and d.request is None, cmd
    assert inner.asked == []


@pytest.mark.parametrize("cmd", [
    "uv run sh -c 'curl https://x'", "uv run curl https://x", "env curl https://x", "npx -c 'curl https://x'",
    "xargs curl < urls.txt", "uv run bash -lc 'git push origin main'", "find . -exec wget x ;",
    "cmd /c curl https://x", "pwsh -Command Invoke-WebRequest https://x",
])
def test_network_off_sees_through_launchers(tmp_path, cmd):
    root = tmp_path / "wt"
    root.mkdir()
    assert "network" in profiles.refusal(profiles.SecurityProfile("restricted", network=False), "Bash",
                                         {"command": cmd}, root), cmd


def test_workgang_cli_through_a_launcher_is_refused_under_every_profile(tmp_path):
    for name in ("trusted-local", "restricted"):
        for cmd in ("uv run sh -c 'workgang inbox'", "env workgang respond 3", "npx -c 'workgang grants'"):
            assert "workgang CLI" in profiles.refusal(profiles.SecurityProfile(name), "Bash", {"command": cmd},
                                                      tmp_path), (name, cmd)


@pytest.mark.parametrize("cmd", LEGIT)
def test_legitimate_commands_still_pass(tmp_path, cmd):
    root = tmp_path / "wt"
    root.mkdir()
    allow = Config.load(tmp_path).allow_list("build") + ["Bash(git -c user.name=*)", "Bash(GIT_EDITOR=true git*)"]
    assert profiles.refusal(profiles.SecurityProfile("restricted", network=False), "Bash", {"command": cmd},
                            root) == "", cmd
    assert permissions.check("Bash", {"command": cmd}, allow, root)[0], cmd


@pytest.mark.parametrize("cmd", [
    "uv run sh -c 'echo hi'", "uv run curl https://x", "uv run python -c 'import os'", "npx cowsay",
    "npm exec cowsay", "pipx run cowsay", "env sh -c 'echo hi'", "git rebase --exec pytest main",
    "git log --output=notes.txt", "uv run env sh", "uv run pytest; uv run sh -c 'echo hi'",
])
def test_allowlist_wildcards_do_not_stretch_over_launched_commands_or_exec_options(tmp_path, cmd):
    """Under every profile: ``Bash(uv run*)`` or ``Bash(git rebase*)`` doesn't cover what the launcher runs or
    an option that runs a command; those need their own entry (or the user's approval)."""
    allow = ["Bash(uv run*)", "Bash(pytest*)", "Bash(git rebase*)", "Bash(git log*)", "Bash(npx*)",
             "Bash(npm exec*)", "Bash(pipx run*)", "Bash(env*)"]
    ok, reason = permissions.check("Bash", {"command": cmd}, allow, tmp_path)
    assert not ok and "not in allowlist" in reason, cmd


def test_launched_command_covered_by_its_own_entry_or_named_by_the_pattern(tmp_path):
    allow = ["Bash(uv run*)", "Bash(pytest*)", "Bash(npx prettier*)", "Bash(bash -c*)", "Bash(ruff*)"]
    for cmd in ("uv run pytest -q", "npx prettier --check .", "bash -c 'ruff check && pytest'"):
        assert permissions.check("Bash", {"command": cmd}, allow, tmp_path)[0], cmd
    assert not permissions.check("Bash", {"command": "bash -c 'ruff check && curl x'"}, allow, tmp_path)[0]
    # a grant is matched the same way: Bash(uv run*) granted doesn't cover `uv run sh -c ...`
    g = permissions.Grant(id=7, pattern="Bash(uv run*)", tool="Bash")
    ok, _, relied = permissions.check_with_grants("Bash", {"command": "uv run sh -c 'rm -rf build'"}, [], tmp_path,
                                                  grants=[g])
    assert not ok and relied == []
    ok, reason, relied = permissions.check_with_grants("Bash", {"command": "uv run pytest"}, ["Bash(pytest*)"],
                                                       tmp_path, grants=[g])
    assert ok and relied == [g] and "grant #7" in reason
    # a pattern that spells the option out does cover it
    assert permissions.check("Bash", {"command": "git rebase --exec 'pytest -q' main"},
                             ["Bash(git rebase --exec 'pytest -q'*)", "Bash(pytest*)"], tmp_path)[0]


def test_default_build_allowlist_has_no_bare_uv_run(tmp_path):
    allow = Config.load(tmp_path).allow_list("build")
    assert "Bash(uv run*)" not in allow and "Bash(uv run pytest*)" in allow


def test_trusted_local_asks_instead_of_refusing(tmp_path):
    """Trusted-local doesn't refuse these outright, but the allowlist doesn't cover them: a permission request."""
    trusted = profiles.SecurityProfile("trusted-local")
    allow = Config.load(tmp_path).allow_list("build")
    for cmd in ("git rebase --exec 'sh x' HEAD~1", "git log --output=/tmp/x", "uv run sh -c 'echo hi'"):
        assert profiles.refusal(trusted, "Bash", {"command": cmd}, tmp_path) == ""
        assert not permissions.check("Bash", {"command": cmd}, allow, tmp_path)[0], cmd


def test_launcher_writes_outside_are_refused(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    out = (tmp_path / "elsewhere").as_posix()
    for cmd in (f"uv run pytest --basetemp={out}", f"pytest --basetemp {out}", f"uv run sh -c 'rm -rf {out}'",
                f"env rm -rf {out}", f"ruff format {out}/x.py", f"ruff check --fix {out}", f"sed -i s/a/b/ {out}",
                f"git worktree add {out}", f"git format-patch -o {out} HEAD~1", f"pytest --junitxml={out}/r.xml",
                f"xargs rm < list -- {out}", f"pytest --cov-report=html:{out}"):
        assert permissions.outside_writes(cmd, root), cmd
    for cmd in ("uv run pytest --basetemp=.tmp", "ruff format src", "git format-patch -o patches HEAD~1",
                f"ruff check {out}", "pytest --junitxml=report.xml"):
        assert not permissions.outside_writes(cmd, root), cmd


def test_command_parser():
    sc = permissions.simple_commands
    assert sc("uv run sh -c 'curl x; rm y' && echo 'a;b'") == [["uv", "run", "sh", "-c", "curl x; rm y"],
                                                              ["echo", "a;b"]]
    assert sc("ls\ncurl x") == [["ls"], ["curl", "x"]]
    assert sc("pytest -q 2>&1 | tail > out.txt") == [["pytest", "-q"], ["tail"]]
    with pytest.raises(permissions.Opaque):
        sc("echo 'unbalanced")
    cmds, problem = permissions.expand("uv run --with x env A=1 bash -c 'npx -c \"curl y\"'")
    assert ["curl", "y"] in cmds and problem == ""
    assert ["python", "-m", "pytest", "-q"] in permissions.expand("uv run -m pytest -q")[0]
    assert permissions.expand("powershell -enc AAAA")[1]
    import shlex
    deep = "true"
    for _ in range(6):
        deep = "sh -c " + shlex.quote(deep)
    assert "nested" in permissions.expand(deep)[1] and permissions.risky_command(deep)
    assert permissions.exec_risk(["git", "-c", "alias.x=!sh", "x"])[1] == "-c"
    assert permissions.exec_risk(["git", "rebase", "--exec=true", "main"])[1] == "--exec"
    assert permissions.exec_risk(["$CMD", "x"])[0]
    assert permissions.exec_risk(["git", "config", "--get", "user.name"]) == ("", "")
    assert permissions.exec_risk(["git", "log", "--output-indicator-new=+"]) == ("", "")


def test_claude_hooks_refuse_arbitrary_execution_under_restricted(tmp_path, monkeypatch):
    FakeClient, ctx, wt = _claude(tmp_path, monkeypatch, RESTRICTED)
    ctx.authorize = lambda tool, args: (True, "grant #1")   # even a grant can't lift these
    seen = {}

    async def check(opts):
        gate = opts.hooks["PreToolUse"][0].hooks[0]
        for cmd in ("git rebase --exec 'sh /tmp/x.sh' HEAD~1", "git log -1 --output=/home/user/.bashrc",
                    "git diff --output=/home/user/.bashrc", "uv run sh -c 'workgang inbox'",
                    "git -c alias.x='!sh' x"):
            args = {"command": cmd}
            r = await gate({"tool_name": "Bash", "tool_input": args}, "t", None)
            assert r["hookSpecificOutput"]["permissionDecision"] == "deny", cmd
            assert (await opts.can_use_tool("Bash", args, None)).behavior == "deny", cmd
        seen["ok"] = True

    FakeClient.script = [[check, _result()]]
    from workgang.runner.claude import ClaudeRunner
    asyncio.run(ClaudeRunner().run(ctx))
    assert seen["ok"] and ctx.bridge.permission is None


def test_claude_default_allowlist_refuses_uv_run_shell(tmp_path, monkeypatch):
    """With the real allowlist (no grant), `uv run sh -c` and `uv run curl` aren't allowed under restricted with
    the network on: a permission request at most, never a silent run."""
    FakeClient, ctx, wt = _claude(tmp_path, monkeypatch, RESTRICTED)

    async def check(opts):
        gate = opts.hooks["PreToolUse"][0].hooks[0]
        for cmd in ("uv run sh -c 'curl https://x'", "uv run curl https://x"):
            r = await gate({"tool_name": "Bash", "tool_input": {"command": cmd}}, "t", None)
            assert r["hookSpecificOutput"]["permissionDecision"] == "deny", cmd
        assert "hookSpecificOutput" not in await gate({"tool_name": "Bash", "tool_input": {"command":
                                                                                           "uv run pytest -q"}},
                                                      "t", None)

    FakeClient.script = [[check, _result()]]
    from workgang.runner.claude import ClaudeRunner
    asyncio.run(ClaudeRunner().run(ctx))


def test_engine_fake_session_refuses_arbitrary_execution_under_restricted(engine, repo, tmp_path):
    cfg = repo / ".workgang" / "config.toml"
    cfg.write_text(cfg.read_text() + RESTRICTED)
    engine.config = Config.load(repo)
    g = engine.create_goal("Ship it", auto_plan=False)
    p = engine.create_plan(g.id, "Main plan", with_planner=False)
    marker = (tmp_path / "pwned").as_posix()
    body = "\n".join([
        f"fake: permission git rebase --exec 'touch {marker}' HEAD~1",
        f"fake: permission git log -1 --output={marker}",
        "fake: permission git log --oneline",
        "fake: write src/ok.py x = 1",
    ])
    t = engine.create_task(p.id, "C2", "build", body)
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    assert not [i for i in engine.store.inbox() if i.type == InboxType.PERMISSION]
    uses = [e["data"] for e in engine.store.events(t.id) if e["type"] == "tool_use"]
    assert sum(1 for u in uses if u.get("decision") == "denied") == 2
    assert any(u.get("decision") == "allowed" and "git log --oneline" in u.get("summary", "") for u in uses)
    assert not Path(marker).exists()


# ---- the server's control key ------------------------------------------------------------------------------
def test_control_key_guards_changes_but_not_reads(engine):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient

    from workgang.server import create_app
    key = "k-" + os.urandom(8).hex()
    assert key not in os.environ.values()
    app = create_app(engine, start_engine=False, port=8765, control_key=key)
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        assert c.get("/api/state").status_code == 200
        r = c.put("/api/settings", json={"max_parallel": 3})
        assert r.status_code == 401 and "control key" in r.json()["error"]
        assert c.post("/api/grants/1/revoke", json={}).status_code == 401
        wrong = c.put("/api/settings", json={"max_parallel": 3}, headers={"x-workgang-token": "wrong"})
        assert wrong.status_code == 401
        ok = c.put("/api/settings", json={"max_parallel": 3}, headers={"x-workgang-token": key})
        assert ok.status_code == 200
        with pytest.raises(Exception):
            with c.websocket_connect("/ws/term/T1"):
                pass
    # without a key (library use, tests) nothing changes
    app = create_app(engine, start_engine=False, port=8765)
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        assert c.put("/api/settings", json={"max_parallel": 2}).status_code == 200


# ---- the effective profile, shown on the task page and in GET /api/tasks/<id> (T35) ----------------------------
def _task(engine, kind="build", agent=""):
    g = engine.create_goal("Show it", auto_plan=False)
    p = engine.create_plan(g.id, "Plan", with_planner=False)
    t = engine.create_task(p.id, "Some work", kind, "")
    if agent:
        t = engine.store.update_task(t.id, agent=agent)
    return t


def _detail(engine, task_id):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient

    from workgang.server import create_app
    app = create_app(engine, start_engine=False, port=8765, control_key="k-" + os.urandom(8).hex())
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        r = c.get(f"/api/tasks/{task_id}")      # a read: no control key needed
        assert r.status_code == 200
        return r.json()


def test_task_detail_shows_the_restricted_profile_with_env_names_but_never_values(engine, repo, monkeypatch):
    cfg = repo / ".workgang" / "config.toml"
    cfg.write_text(cfg.read_text() + RESTRICTED + 'network = false\nenv = ["DATABASE_URL", "NOT_SET_ANYWHERE"]\n')
    engine.config = Config.load(repo)
    monkeypatch.setenv("DATABASE_URL", "postgres://user:hunter2-db@db")
    monkeypatch.setenv("SOME_OTHER_SECRET", "hunter2-other")
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    t = _task(engine)
    engine.grant_permission(pattern="Bash(make test*)", scope="task", task_id=t.id, by="Tom")
    d = _detail(engine, t.id)
    sec = d["security"]
    assert sec["profile"] == "restricted" and sec["available"] and sec["supported_by_agent"]
    assert sec["sandboxed"] is False and sec["sandbox_note"].startswith("not sandboxed")
    assert sec["read"]["anywhere"] is True
    assert sec["write"]["paths"] == [str(engine.git.worktree_path(t.id))] and sec["write"]["shell_checked"]
    assert sec["network"]["tools"] is False and "WebFetch" in sec["tools"]["off"]
    assert sec["tools"]["allow"] == engine.allow_for(engine.store.task(t.id))
    assert "TodoWrite" in sec["tools"]["unchecked"] and "Read" not in sec["tools"]["unchecked"]
    env = sec["env"]
    assert env["all"] is False and "DATABASE_URL" in env["names"] and "PATH" in env["names"]
    assert "SOME_OTHER_SECRET" not in env["names"] and env["missing"] == ["NOT_SET_ANYWHERE"]
    assert [g["pattern"] for g in sec["grants"]] == ["Bash(make test*)"]
    assert "hunter2" not in json.dumps(d)


def test_trusted_local_lists_every_name_and_no_value(engine, monkeypatch):
    monkeypatch.setenv("SOME_OTHER_SECRET", "hunter2-other")
    t = _task(engine)
    d = _detail(engine, t.id)
    sec = d["security"]
    assert sec["profile"] == "trusted-local" and sec["sandboxed"] is False
    assert sec["env"]["all"] is True and "SOME_OTHER_SECRET" in sec["env"]["names"]
    assert sec["network"]["tools"] is True and not sec["tools"]["off"]
    assert "Read" in sec["tools"]["unchecked"] and not sec["write"]["shell_checked"]
    assert "hunter2" not in json.dumps(d)


@pytest.mark.parametrize("name", ["trusted-local", "restricted", "sandboxed"])
def test_never_shown_as_sandboxed_while_no_sandbox_enforces(engine, name):
    """Whatever the profile is called, even "sandboxed" (which the config loader refuses without an image, so set it
    behind its back here), a session no sandbox confines is reported as not sandboxed."""
    engine.config.data["security"] = {"profile": name}
    t = _task(engine)
    sec = _detail(engine, t.id)["security"]
    assert sec["profile"] == name and sec["sandboxed"] is False
    assert "not sandboxed" in sec["sandbox_note"]
    if name == "sandboxed":
        assert sec["available"] is False and sec["supported_by_agent"] is False
        assert "sandboxed profile unavailable" in sec["sandbox_note"]


def test_cli_agent_profile_says_its_tool_calls_are_not_checked(engine, monkeypatch):
    engine.config.data["agents"] = {"codex": {"type": "cli", "preset": "codex", "pass_env": ["OPENAI_API_KEY"],
                                              "restricted_command": ["codex", "--sandbox"]}}
    engine.config.data["security"] = {"profile": "restricted"}
    monkeypatch.setenv("OPENAI_API_KEY", "sk-hunter2")
    t = _task(engine, agent="codex")
    sec = profiles.effective(engine, engine.store.task(t.id))
    assert sec["backend"] == "cli" and sec["tool_gating"] == "none"
    assert sec["tools"]["checked"] is False and not sec["tools"]["unchecked"]
    assert not sec["write"]["shell_checked"] and "merge gate" in sec["write"]["note"]
    assert "OPENAI_API_KEY" in sec["env"]["names"] and "sk-hunter2" not in json.dumps(sec)


# ---- T123: gaps in the restricted outside-write check (security finding M2) --------------------------------------
def _m2_setup(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "USERPROFILE": str(home), "TMPDIR": str(tmp_path / "tmp"), "PATH": os.defpath}
    return root, home, env


def test_redirection_forms_are_parsed(tmp_path):
    root, home, env = _m2_setup(tmp_path)
    out = (home / ".profile").as_posix()
    for cmd in (f"cat x >& {out}", f"cat x >&{out}", f"cat x &> {out}", f"cat x &>> {out}", f"cat x >| {out}",
                f"cat x 2>> {out}", f"cat x <> {out}", f'cat x >& "{out}"'):
        assert permissions.outside_writes(cmd, root, env) == [out], cmd
    for cmd in ("cat x 2>&1", "cat x >&2", "cat x 1>&2", "cat x >&-", "cat x &> log.txt", "cat x >& log.txt",
                "cat x > /dev/null 2>&1"):
        assert permissions.outside_writes(cmd, root, env) == [], cmd


def test_variables_in_write_targets_are_expanded(tmp_path):
    root, home, env = _m2_setup(tmp_path)
    for cmd in ("mkdir -p $HOME/.config/autostart", 'cat x > "$HOME/.bashrc"', "cat x > ${HOME}/.bashrc",
                "dir > %USERPROFILE%\\x", "dir > %userprofile%\\x", "echo x > $env:USERPROFILE\\x",
                "echo x > $Env:userprofile/x", "cp a ~/x", "touch $TMPDIR/x", "git -C $HOME commit -m x",
                "pytest --basetemp=$HOME/t", "cd $HOME", "cd ${PWD}/.."):
        assert permissions.outside_writes(cmd, root, env), cmd
    # variables that resolve inside the worktree, or aren't write targets, are fine
    inside_env = {**env, "OUT": str(root / "build")}
    for cmd in ("touch $OUT/x", "cat x > $PWD/notes.txt", "echo $HOME > notes.txt", 'echo "$HOME" > notes.txt',
                "rm -rf $OUT"):
        assert permissions.outside_writes(cmd, root, inside_env) == [], cmd


def test_unexpandable_variables_count_as_outside(tmp_path):
    root, home, env = _m2_setup(tmp_path)
    for cmd in ("cat a > $X/y", "X=/etc; touch $X/y", "cat a > $1", "cat a > ${HOME:-/x}/y", "rm -rf $UNSET_DIR",
                "cat a > %NOPE%\\y", "cat a > ~no-such-user-wg/x"):
        assert permissions.outside_writes(cmd, root, env), cmd


def test_output_options_and_globs(tmp_path):
    root, home, env = _m2_setup(tmp_path)
    out = (home / "o").as_posix()
    for cmd in (f"git log --output={out}", f"git diff --output {out}", f"tool --output={out}", f"curl -o{out} u",
                f"curl -o {out} u", f"sort -o{out} x", f"wget -O{out} u", f"pytest --junitxml=$HOME/r.xml",
                f"curl --output=$HOME/x u", f"rm -rf {home.as_posix()}/*", "rm -rf ~/*", f"dd if=a of={out}",
                f"curl -sSLo {out} u", f"wget -qO {out} u"):
        assert permissions.outside_writes(cmd, root, env), cmd
    for cmd in ("rm *.pyc", "rm -rf build/*", "rm src/*/x.pyc", "curl -o out.bin u", "sort -ofile x",
                "grep -o x file", "tool --output=out/r.txt", "curl -sSLo out.bin u", "wget -qO- u"):
        assert permissions.outside_writes(cmd, root, env) == [], cmd


def test_restricted_refuses_variable_targets_with_the_sessions_environment(tmp_path, monkeypatch):
    root, home, _ = _m2_setup(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("WG_SECRET_DIR", str(root))            # in Workgang's environment, not the session's
    prof = profiles.SecurityProfile("restricted")
    for cmd in ("mkdir -p $HOME/.config/autostart", 'cat x > "$HOME/.bashrc"', "dir > %USERPROFILE%\\x",
                "cat x >& ~/.profile", "touch $WG_SECRET_DIR/x"):
        why = profiles.refusal(prof, "Bash", {"command": cmd}, root)
        assert "writes only inside the task worktree" in why, cmd
    trusted = profiles.SecurityProfile("trusted-local")
    assert profiles.refusal(trusted, "Bash", {"command": "touch $HOME/x"}, root) == ""


# ---- T124: the refusal of Workgang's own API, broadened (security finding M3) ------------------------------------
def test_api_routes_from_the_review_are_refused_under_every_profile():
    for name in ("trusted-local", "restricted"):
        prof = profiles.SecurityProfile(name, api_port=8765)
        for cmd in ("nc localhost 8765", "telnet 127.0.0.1 8765", "P=8765; curl localhost:$P/api/inbox/1/respond",
                    "curl localhost:$P/api", "curl localhost:${PORT}/api", "curl -K req.cfg", "curl -sK req.cfg",
                    "curl --config=req.cfg", "nc -zv 127.1 8765", "ncat 127.0.0.1 $P", "telnet localhost %P%",
                    "curl 0x7f000001:8765", "curl localhost:08765", "socat - TCP:localhost:8765",
                    "curl --port 8765 localhost", "nc host.docker.internal 8765", "curl foo.localhost:8765",
                    "python -c \"s.connect(('localhost', port))\"", "uv run curl -K req.cfg", "wget -i urls.txt",
                    "CURL_HOME=. curl http://example.com", "sh -c 'nc localhost 8765'"):
            assert profiles.refusal(prof, "Bash", {"command": cmd}, None), (name, cmd)
        for tool, args in (("mcp__playwright__browser_navigate", {"url": "http://127.0.0.1:8765/"}),
                           ("mcp__puppeteer__navigate", {"url": "http://localhost:8765/#/inbox"}),
                           ("mcp__sockets__connect", {"host": "127.0.0.1", "port": 8765}),
                           ("mcp__http__request", {"request": {"url": "http://[::1]:8765/api/grants"}}),
                           ("WebFetch", {"url": "http://localhost:8765/api/settings"}),
                           ("SomeFutureShell", {"command": "nc localhost 8765"})):
            assert "Workgang's own API" in profiles.refusal(prof, tool, args, None), (name, tool)


def test_api_check_leaves_ordinary_calls_alone():
    prof = profiles.SecurityProfile("restricted", api_port=8765)
    for cmd in ("curl https://example.com", "npm run dev -- --port 3000", "curl localhost:3000", "pytest -q",
                "echo 8765", "grep -rn localhost src", "grep -rn localhost $DIR", "nc localhost 18765",
                "curl http://localhost:3000/a?x=87650", "curl -k https://example.com", "wget -O out.html https://x"):
        assert profiles.refusal(prof, "Bash", {"command": cmd}, None) == "", cmd
    for tool, args in (("Write", {"file_path": "docs/x.md", "content": "open http://127.0.0.1:8765"}),
                       ("Edit", {"file_path": "a.py", "old_string": "8000", "new_string": "localhost:8765"}),
                       ("Grep", {"pattern": "localhost:8765"}), ("mcp__workgang__share_note", {"text": "localhost:8765"}),
                       ("mcp__sockets__connect", {"host": "127.0.0.1", "port": 3000}),
                       ("mcp__playwright__browser_navigate", {"url": "https://example.com/"})):
        assert profiles.refusal(prof, tool, args, None) == "", tool


def test_browser_tools_may_not_open_loopback_under_restricted():
    restricted = profiles.SecurityProfile("restricted", api_port=8765)
    trusted = profiles.SecurityProfile("trusted-local", api_port=8765)
    for tool, args in (("mcp__playwright__browser_navigate", {"url": "http://localhost:3000/"}),
                       ("mcp__chrome-devtools__new_page", {"url": "http://127.0.0.1:5173"}),
                       ("mcp__browsermcp__browser_navigate", {"url": "http://[::1]:9999/"})):
        assert "browser" in profiles.refusal(restricted, tool, args, None), tool
        assert profiles.refusal(trusted, tool, args, None) == "", tool      # only the API's port, there
    assert profiles.refusal(restricted, "mcp__github__get_issue", {"url": "http://localhost:3000/"}, None) == ""


def test_bind_host_counts_as_loopback():
    prof = profiles.SecurityProfile("trusted-local", api_host="192.168.1.20", api_port=9000)
    assert profiles.refusal(prof, "Bash", {"command": "nc 192.168.1.20 9000"}, None)
    assert profiles.refusal(prof, "Bash", {"command": "nc localhost 9000"}, None)
    assert profiles.refusal(prof, "Bash", {"command": "nc localhost 8765"}, None) == ""


def test_browser_tools_are_known_by_their_server():
    assert profiles._browser_tool("mcp__playwright__browser_navigate")
    assert profiles._browser_tool("mcp__chrome-devtools__navigate_page")
    assert profiles._browser_tool("mcp__claude-in-chrome__navigate")
    assert profiles._browser_tool("mcp__acme__browser_open")
    assert not profiles._browser_tool("mcp__knowledge__search")
    assert not profiles._browser_tool("mcp__github__create_issue")
    assert not profiles._browser_tool("WebFetch")


def test_a_kind_with_a_weaker_profile_is_flagged_at_start_up(tmp_path):
    """I3 (T127): planners choose the kinds of the tasks they propose, so a kind that runs weaker than the project's
    profile is pointed out; a stricter one isn't."""
    cfg = cfg_at(tmp_path, RESTRICTED + '[security.kinds]\nreview = "trusted-local"\n')
    assert any("security.kinds gives review" in w and "draft" in w for w in cfg.warnings)
    assert profiles.for_task(cfg, Task(id="T9", plan_id="P1", title="r", kind=Kind.REVIEW)).name == "trusted-local"
    assert not cfg_at(tmp_path, '[security]\nprofile = "trusted-local"\n[security.kinds]\nbuild = "restricted"\n'
                      ).warnings
