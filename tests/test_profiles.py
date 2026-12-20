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
