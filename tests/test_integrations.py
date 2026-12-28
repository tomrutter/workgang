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


# ---- automation hooks and the export (T54) ------------------------------------------------------------------------
def _hook_cfg(tmp_path, **hooks):
    cfg = Config.load(tmp_path)
    cfg.data["hooks"] = {"webhook_url": "https://ci.example.test/h", **hooks}
    return cfg


def _ev(type_, data, task_id="T1", id_=1):
    return {"type": type_, "task_id": task_id, "data": data, "ts": 1765000000.0, "id": id_, "actor": "system",
            "reason": ""}


def test_hook_event_filtering(tmp_path):
    cfg = _hook_cfg(tmp_path)
    # the default selection: transitions, inbox items and landings
    assert notify.hook_selection(cfg)[0] == {"status": "transition", "inbox": "inbox", "merged": "landed"}
    assert notify.hook_wanted(cfg, "status", _ev("status", {"from": "ready", "to": "running"})) == "transition"
    assert notify.hook_wanted(cfg, "merged", _ev("merged", {"sha": "abc"})) == "landed"
    assert notify.hook_wanted(cfg, "assistant", _ev("assistant", {"text": "hi"})) == ""     # transcripts never
    assert notify.hook_wanted(cfg, "warning", _ev("warning", {"text": "x"})) == ""
    assert notify.hook_wanted(cfg, "status", {**_ev("status", {"to": "done"}), "id": None}) == ""   # UI-only push
    # a narrower selection, by status and task
    cfg = _hook_cfg(tmp_path, events=["transition", "error", "bogus"], statuses=["done", "error"], tasks=["T1"])
    chosen, unknown = notify.hook_selection(cfg)
    assert set(chosen) == {"status", "error", "gate_failed"} and unknown == ["bogus"]
    assert notify.hook_wanted(cfg, "status", _ev("status", {"from": "ready", "to": "running"})) == ""
    assert notify.hook_wanted(cfg, "status", _ev("status", {"from": "merging", "to": "done"})) == "transition"
    assert notify.hook_wanted(cfg, "status", _ev("status", {"to": "done"}, task_id="T2")) == ""
    assert notify.hook_wanted(cfg, "inbox", _ev("inbox", {"item": {"id": 1}, "new": True})) == ""
    assert set(notify.hook_selection(_hook_cfg(tmp_path, events=["*"]))[0].values()) == set(notify.HOOK_EVENTS)
    # off without a URL; the URL may come from the environment
    hooks = notify.Hooks(Config.load(tmp_path), "proj")
    hooks.synchronous = True
    hooks.on_event("status", _ev("status", {"to": "done"}))
    assert not hooks.sent and not hooks.enabled()


def test_hook_payload_redaction_retries_and_signature(tmp_path, monkeypatch):
    from workgang.redact import Redactor
    monkeypatch.setenv("WG_HOOK_URL", "https://ci.example.test/from-env")
    cfg = _hook_cfg(tmp_path, webhook_url="", webhook_url_env="WG_HOOK_URL", events=["inbox", "transition"])
    secret = "sk-ant-api03-" + "x" * 40
    redactor = Redactor({"env:MY_API_KEY": "hunter2-hunter2-hunter2"})
    hooks = notify.Hooks(cfg, "proj", redactor)
    hooks.synchronous = True
    hooks.sleep = lambda s: None
    answers = iter([500, OSError("refused"), 204])
    calls = []

    def post(url, raw, headers):
        calls.append((url, raw, headers))
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a
    hooks.post = post
    item = {"id": 7, "type": "question", "open": True, "payload": {
        "questions": [{"question": f"Use key {secret} or hunter2-hunter2-hunter2?"}],
        "pending_message": "the whole prompt body"}}
    hooks.on_event("inbox", _ev("inbox", {"item": item, "new": True}, id_=42))
    assert len(calls) == 3 and all(c[0] == "https://ci.example.test/from-env" for c in calls)   # retried twice
    raw = calls[-1][1]
    assert secret.encode() not in raw and b"hunter2-hunter2-hunter2" not in raw and b"whole prompt body" not in raw
    body = json.loads(raw)
    assert body["hook"] == "inbox" and body["event"]["payload"]["action"] == "opened"
    assert body["event"]["id"] == 42 and body["event"]["ts"] == "2025-12-06T05:46:40.000Z"
    assert "X-Workgang-Signature" not in calls[-1][2]                  # no secret_env: unsigned
    # a 4xx is the endpoint refusing the body: no retry, one warning
    warnings = []
    hooks.warn = warnings.append
    hooks.post = lambda url, raw, headers: calls.append(raw) or 400
    calls.clear()
    hooks.on_event("status", _ev("status", {"from": "ready", "to": "running"}, id_=43))
    assert len(calls) == 1 and warnings and "HTTP 400" in warnings[0]
    # prompt bodies in transcript-like payloads are stubbed too (the export's rules)
    out = notify.hook_payload("transition", "handoff", _ev("handoff", {"summary": "secret plan"}), "p")
    assert "secret plan" not in json.dumps(out)
    # the real sender posts, from a background thread, in order
    hooks2 = notify.Hooks(cfg, "proj")
    got = []
    hooks2.post = lambda url, raw, headers: got.append(json.loads(raw)["event"]["id"]) or 200
    for i in range(5):
        hooks2.on_event("status", _ev("status", {"to": "done"}, id_=100 + i))
    assert hooks2.flush(timeout=5)
    assert got == [100, 101, 102, 103, 104]


def test_export_contents_and_cli(engine, repo, capsys, monkeypatch):
    import asyncio

    from workgang.cli import main
    from workgang.service import Service
    secret_url = "https://hooks.example.test/notify-abcdefghijklmnop"
    engine.config.data["extra"] = {"api_key": secret_url}      # a config secret the redactor knows
    g = engine.create_goal("G", auto_plan=False)
    p = engine.create_plan(g.id, "P", with_planner=False)
    t = engine.create_task(p.id, "Build", "build", "fake: write src/e.txt e\nfake: commit add e",
                           acceptance=[{"id": "ok", "kind": "command", "command": "python -c \"pass\"",
                                        "required": True}])
    x = engine.create_task(p.id, "Outside", "external")
    engine.store.emit("user_message", {"text": f"use {secret_url} and this long prompt"}, task_id=t.id, actor="user")
    engine.store.emit("assistant", {"text": "transcript words"}, task_id=t.id, actor="backend")

    async def go():
        await engine.wait_idle()
        svc = Service(engine)
        return await svc.call("project.export"), await svc.call("project.export", {"task": t.id, "transcripts": True})
    doc, one = asyncio.run(go())
    assert doc["format"] == "workgang-export" and doc["api_version"] == 1 and doc["redacted"] is True
    assert doc["status"]["api_version"] == 1 and doc["transcripts"] == "left out"
    rows = {r["task"]["id"]: r for r in doc["tasks"]}
    assert set(rows) == {t.id, x.id}
    built = rows[t.id]
    assert built["task"]["status"] == "done"
    assert [e["payload"]["to"] for e in built["events"] if e["type"] == "status"][-1] == "done"
    assert any(e["type"] == "merged" for e in built["events"])
    assert built["runs"] and built["merge_ops"] and built["merge_ops"][-1]["state"] == "COMPLETED"
    assert any(ev["status"] == "passed" for ev in built["evidence"])          # the gate's evidence
    assert not any(e["type"] == "assistant" for e in built["events"])         # transcripts left out by default
    assert [i["task_id"] for i in doc["inbox"]] == [x.id]
    text = json.dumps(doc)
    assert secret_url not in text and "abcdefghijklmnop" not in text and "this long prompt" not in text
    # one task, with transcripts
    assert [r["task"]["id"] for r in one["tasks"]] == [t.id] and one["task"] == t.id
    assert any(e["type"] == "assistant" for e in one["tasks"][0]["events"]) and one["project_events"] == []
    # the CLI: --json, --out and the summary
    main(["export", "--repo", str(repo), "--json"])
    printed = json.loads(capsys.readouterr().out)
    assert {r["task"]["id"] for r in printed["tasks"]} == {t.id, x.id} and "abcdefghijklmnop" not in json.dumps(printed)
    out = repo.parent / "export.json"
    main(["export", "--repo", str(repo), "--out", str(out), "--task", t.id])
    assert "exported 1 tasks" in capsys.readouterr().out
    assert json.loads(out.read_text(encoding="utf-8"))["tasks"][0]["task"]["id"] == t.id
    main(["export", "--repo", str(repo)])
    summary = capsys.readouterr().out
    assert t.id in summary and "evidence 1 passed/0 failed" in summary
    import pytest
    with pytest.raises(SystemExit) as e:
        main(["export", "--repo", str(repo), "--task", "T999"])
    assert e.value.code == 3
