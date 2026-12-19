"""Units for notifications, agent CLIs, the GitHub wrapper and doctor."""
import json

from conftest import git

from workgang import notify
from workgang.config import Config
from workgang.doctor import render, run_checks
from workgang.github import GitHubCli
from workgang.runner.cli import CliRunner, parse_output, profile


def test_notification_formats():
    for fmt, check in [("slack", lambda b: "T3 has a question" in json.loads(b)["text"]),
                       ("discord", lambda b: "T3" in json.loads(b)["content"]),
                       ("json", lambda b: json.loads(b)["title"] == "T3 has a question"),
                       ("ntfy", lambda b: b.decode().startswith("Build: Which DB?"))]:
        head, detail = notify.describe("question", "T3", "Build", {"questions": [{"question": "Which DB?"}]})
        req = notify.build_request(fmt, "https://example.com/h", head, detail, "", {})
        assert check(req.data), fmt


def test_notifier_only_for_configured_kinds(tmp_path):
    cfg = Config.load(tmp_path)
    cfg.data["notify"].update(webhook_url="https://example.com/h", on=["error"])
    n = notify.Notifier(cfg, lambda _t: "Title")
    n.synchronous = True
    n._send = lambda msg: None
    item = {"id": 1, "type": "question", "open": True, "payload": {}}
    n.on_event("inbox", {"task_id": "T1", "data": {"item": item}})
    assert n.sent == []
    n.on_event("inbox", {"task_id": "T1", "data": {"item": {**item, "id": 2, "type": "error",
                                                            "payload": {"reason": "boom"}}}})
    assert n.sent[0]["head"] == "T1 needs attention"


def test_parse_agent_output():
    out = parse_output("working...\nWORKGANG-NOTE: interface GET /x\n**WORKGANG-RESULT: done**\nDid it.\nAll tests pass.")
    assert out["result"] == "done" and out["summary"] == "Did it.\nAll tests pass."
    assert out["notes"] == [("interface", "GET /x")]
    assert parse_output("WORKGANG-RESULT: blocked no network")["arg"] == "no network"
    assert parse_output("WORKGANG-REVIEW: changes\nfix x.py")["review"] == ("changes", "fix x.py")
    assert parse_output("nothing")["result"] is None


def test_cli_presets_and_command_line(tmp_path):
    from workgang.models import Kind, Task
    from workgang.runner import Bridge, RunContext
    prof = profile({"preset": "codex"})
    assert prof["command"][:2] == ["codex", "exec"]
    r = CliRunner({"preset": "codex"})
    assert r.supports_resume
    t = Task(id="T1", plan_id="P1", title="x", kind=Kind.BUILD)
    ctx = RunContext(task=t, cwd=tmp_path, message="m", session_id="abc", allow=[], bridge=Bridge(),
                     config=Config.load(tmp_path), emit=lambda *a: None, on_session=lambda s: None, model="o3")
    argv = r._argv(ctx, "PROMPT")
    assert "resume" in argv and "abc" in argv and argv[-2:] == ["-m", "o3"] and "PROMPT" in argv
    assert not CliRunner({"preset": "gemini"}).supports_resume


def test_github_status_parsing(tmp_path, monkeypatch):
    gh = GitHubCli(tmp_path)
    view = {"state": "OPEN", "headRefOid": "abc", "reviewDecision": "CHANGES_REQUESTED",
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "tests", "status": "COMPLETED", "conclusion": "FAILURE",
                 "detailsUrl": "https://github.com/o/r/actions/runs/5/job/9"},
                {"__typename": "CheckRun", "name": "lint", "status": "IN_PROGRESS", "conclusion": ""},
                {"__typename": "StatusContext", "context": "ci/other", "state": "SUCCESS"}],
            "reviews": [{"id": "R1", "author": {"login": "tom"}, "state": "CHANGES_REQUESTED", "body": "Rename it"}],
            "comments": [{"id": "C1", "author": {"login": "amy"}, "body": "nice"}]}
    inline = [{"id": 3, "user": {"login": "tom"}, "path": "a.py", "line": 4, "body": "off by one"}]
    calls = []

    def fake_run(*args, stdin=None, timeout=0):
        calls.append(args)
        if args[0] == "pr":
            return json.dumps(view)
        if args[0] == "api":
            return json.dumps(inline)
        return "log line\n"

    monkeypatch.setattr(gh, "_run", fake_run)
    st = gh.status(7)
    assert st.state == "OPEN" and st.head_sha == "abc" and st.checks_pending
    assert st.failed_checks == [{"name": "tests", "url": "https://github.com/o/r/actions/runs/5/job/9"}]
    assert {f["id"] for f in st.feedback} == {"review:R1", "comment:C1", "inline:3"}
    assert any(f["path"] == "a.py:4" for f in st.feedback)
    assert gh.failed_log("https://github.com/o/r/actions/runs/5/job/9") == "log line\n"
    assert calls[-1][:5] == ("run", "view", "5", "--job", "9")
    assert gh.failed_log("https://ci.example.com/x") == ""


def test_doctor(repo, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    checks = {c.name: c for c in run_checks(repo)}
    assert checks["git"].status == "ok" and checks["Repository"].status == "ok"
    assert checks["Project"].status == "warn"            # not initialised yet
    assert checks["Authentication"].status == "fail"
    text = render(list(checks.values()))
    assert "fix: Run `workgang init`." in text and "problem(s)" in text


def test_doctor_pr_mode_needs_a_remote(repo, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    (repo / ".workgang").mkdir()
    (repo / ".workgang" / "config.toml").write_text('[git]\nland = "pr"\n')
    git(repo, "add", "-A")
    checks = {c.name: c for c in run_checks(repo)}
    assert checks["Remote"].status == "fail"
    assert "GitHub CLI" in checks


def test_doctor_lists_backends_and_capabilities(repo, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    (repo / ".workgang").mkdir()
    (repo / ".workgang" / "config.toml").write_text(
        '[gate]\nreviewer = true\nreviewer_agent = "weak"\n'
        '[agents.codex]\ntype = "cli"\npreset = "codex"\n'
        '[agents.weak]\ntype = "fake"\ncapabilities = { reviewer = false }\n')
    checks = {c.name: c for c in run_checks(repo)}
    claude, codex, weak = checks["Backend 'claude'"], checks["Backend 'codex'"], checks["Backend 'weak'"]
    assert claude.status == "ok" and "default" in claude.detail and "takeover" in claude.lines[0]
    assert codex.status == "ok" and any(x.startswith("lacks takeover") for x in codex.lines)
    assert weak.status == "fail" and "reviewer" in weak.detail and "gate.reviewer_agent" in weak.fix
    text = render(list(checks.values()))
    assert "Backend 'codex': type cli" in text and "       lacks live_questions (no):" in text


def test_gh_timeout_is_reported_not_raised(repo, monkeypatch):
    import subprocess as sp
    from workgang.github import GitHubCli

    def slow(*a, **k):
        raise sp.TimeoutExpired(a[0], k.get("timeout"))
    monkeypatch.setattr(sp, "run", slow)
    assert "timed out" in GitHubCli(repo).available()
