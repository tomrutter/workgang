"""CI mode for `workgang run` (G2, T66). Local runs must not change: see test_local_run_ignores_ci_env."""
import asyncio
import shutil

import pytest
from conftest import git, run

from workgang import ci
from workgang.cli import main
from workgang.engine import Engine
from workgang.models import Mode, Status
from workgang.runner.fake import FakeRunner


def plan_of(engine):
    g = engine.create_goal("Ship it", auto_plan=False)
    return engine.create_plan(g.id, "Main plan", with_planner=False)


def capped(engine, tasks=5, usd=5.0):
    engine.set_caps(Mode.UNATTENDED, max_tasks=tasks, max_usd=usd)


# ==== preflight ==============================================================================================
def test_preflight_refuses_a_run_with_no_restored_state(engine):
    capped(engine)
    with pytest.raises(ci.CIRefusal, match="--fresh"):
        ci.preflight(engine, Mode.UNATTENDED, had_state=False, fresh=False)
    ci.preflight(engine, Mode.UNATTENDED, had_state=False, fresh=True)
    ci.preflight(engine, Mode.UNATTENDED, had_state=True, fresh=False)


def test_preflight_refuses_unattended_without_both_caps(engine):
    with pytest.raises(ci.CIRefusal, match="max_tasks and max_usd"):
        ci.preflight(engine, Mode.UNATTENDED, had_state=True, fresh=False)
    engine.set_caps(Mode.UNATTENDED, max_tasks=3)
    with pytest.raises(ci.CIRefusal):
        ci.preflight(engine, Mode.UNATTENDED, had_state=True, fresh=False)
    engine.set_caps(Mode.UNATTENDED, max_usd=2.0)
    ci.preflight(engine, Mode.UNATTENDED, had_state=True, fresh=False)
    ci.preflight(engine, Mode.ATTENDED, had_state=True, fresh=False)   # caps are an unattended rule


def test_preflight_refuses_subscription_auth(engine):
    capped(engine)
    engine.config.data.setdefault("claude", {})["auth"] = "subscription"
    with pytest.raises(ci.CIRefusal, match="subscription"):
        ci.preflight(engine, Mode.UNATTENDED, had_state=True, fresh=False)


def test_ci_mode_is_opt_in():
    assert not ci.in_ci(env={"CI": "true", "GITHUB_ACTIONS": "true"})
    assert ci.in_ci(env={"WORKGANG_CI": "1"})
    assert not ci.in_ci(env={"WORKGANG_CI": "false"})
    assert ci.in_ci(flag=True, env={})


# ==== outcome and exit codes =================================================================================
def test_exit_code_done_when_everything_finished(engine):
    p = plan_of(engine)
    engine.set_mode(Mode.UNATTENDED)
    capped(engine)
    before = ci.snapshot(engine)
    t = engine.create_task(p.id, "Build", "build", "fake: write a.txt one\nfake: commit add a")
    run(engine.wait_idle())
    o = ci.outcome(engine, Mode.UNATTENDED, before)
    assert engine.store.task(t.id).status == Status.DONE
    assert o.code == ci.EXIT_DONE and o.finished == [t.id]


def test_exit_code_waiting_when_a_question_is_parked(engine):
    p = plan_of(engine)
    engine.set_mode(Mode.ATTENDED)
    before = ci.snapshot(engine)
    engine.create_task(p.id, "Ask", "build", "fake: ask Which colour?")
    run(engine.wait_idle())
    o = ci.outcome(engine, Mode.ATTENDED, before)
    assert o.code == ci.EXIT_WAITING
    assert o.inbox and o.inbox[0]["type"] == "question"


def test_exit_code_error_on_a_failed_task(engine):
    p = plan_of(engine)
    engine.set_mode(Mode.UNATTENDED)
    capped(engine)
    before = ci.snapshot(engine)
    t = engine.create_task(p.id, "Broken", "build", "fake: fail something broke")
    run(engine.wait_idle())
    o = ci.outcome(engine, Mode.UNATTENDED, before)
    assert engine.store.task(t.id).status == Status.ERROR
    assert o.code == ci.EXIT_ERROR and o.errors[0][0] == t.id


def test_exit_code_error_when_the_cap_is_reached(engine):
    p = plan_of(engine)
    engine.set_mode(Mode.UNATTENDED)
    capped(engine, tasks=1)
    before = ci.snapshot(engine)
    engine.create_task(p.id, "One", "build", "fake: write a.txt 1\nfake: commit a")
    engine.create_task(p.id, "Two", "build", "fake: write b.txt 2\nfake: commit b")
    run(engine.wait_idle())
    o = ci.outcome(engine, Mode.UNATTENDED, before)
    assert o.cap and o.code == ci.EXIT_ERROR


def test_report_writes_the_job_summary_and_annotations(engine, tmp_path, capsys):
    o = ci.Outcome(ci.EXIT_ERROR, {"done": 1, "error": 1}, ["T1"], [("T2", "gate failed\nline two")], [],
                   [{"id": 4, "task": "T3", "type": "question", "title": "Which?"}], 0.5)
    summary = tmp_path / "summary.md"
    ci.report(o, env={"GITHUB_STEP_SUMMARY": str(summary), "GITHUB_ACTIONS": "true"})
    text = summary.read_text(encoding="utf-8")
    assert "## Workgang run" in text and "T2" in text and "#4 question on T3" in text
    out = capsys.readouterr().out
    assert "::error title=Workgang T2::gate failed%0Aline two" in out
    assert "::warning title=Workgang T3 needs you::" in out


def test_report_is_silent_outside_github_actions(tmp_path, capsys):
    ci.report(ci.Outcome(ci.EXIT_DONE), env={})
    assert capsys.readouterr().out == ""


# ==== work in progress across runners ========================================================================
def _with_remote(repo, tmp_path):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    return bare


def test_deadline_parks_a_task_and_a_new_runner_carries_on(engine, repo, tmp_path):
    bare = _with_remote(repo, tmp_path)
    p = plan_of(engine)
    engine.set_mode(Mode.UNATTENDED)
    capped(engine)
    t = engine.create_task(p.id, "Slow", "build", "fake: write part1.txt first half\nfake: sleep 30\n"
                                                    "fake: commit finish")

    async def until_deadline():
        try:
            await asyncio.wait_for(engine.wait_idle(timeout=120), timeout=1.5)
        except TimeoutError:
            await engine.shutdown()
            return True
        return False
    assert run(until_deadline())
    engine.recover()
    assert engine.store.task(t.id).status == Status.READY
    assert ci.save_wip(engine) == [t.id]
    assert git(bare, "show", f"refs/workgang-wip/{t.id}:part1.txt").strip() == "first half"

    # a new runner: a fresh clone with the restored state.db, no worktrees, no local task branch
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(bare), str(clone))
    git(clone, "config", "user.email", "t@example.com")
    git(clone, "config", "user.name", "Test")
    shutil.copytree(repo / ".workgang", clone / ".workgang", dirs_exist_ok=True)
    cfg = (clone / ".workgang" / "config.toml")
    cfg.write_text(cfg.read_text().replace((tmp_path / "wt").as_posix(), (tmp_path / "wt2").as_posix()))
    e2 = Engine(clone, runner=FakeRunner())
    e2.sync_from_files()
    assert ci.restore_wip(e2) == [t.id]
    had_session = e2.store.task(t.id).session_id
    forgotten = ci.forget_sessions(e2)
    assert (t.id in forgotten) == bool(had_session)
    assert e2.store.task(t.id).session_id is None
    wt = e2.git.create_worktree(t.id)
    assert (wt / "part1.txt").read_text().strip() == "first half"


def test_save_wip_deletes_refs_of_finished_tasks(engine, repo, tmp_path):
    bare = _with_remote(repo, tmp_path)
    p = plan_of(engine)
    engine.set_mode(Mode.UNATTENDED)
    capped(engine)
    t = engine.create_task(p.id, "Quick", "build", "fake: write q.txt q\nfake: commit q")
    git(repo, "push", "-q", "origin", f"main:refs/workgang-wip/{t.id}")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    ci.save_wip(engine)
    assert git(bare, "for-each-ref", "refs/workgang-wip/") == ""


def test_wip_steps_do_nothing_without_a_remote(engine):
    assert ci.restore_wip(engine) == []
    assert ci.save_wip(engine) == []


# ==== the command ===========================================================================================
def _project(repo, tmp_path):
    (repo / ".workgang").mkdir()
    (repo / ".workgang" / "config.toml").write_text(
        f'[git]\nworktree_root = "{(tmp_path / "wt").as_posix()}"\n'
        '[gate]\ncommands = ["python -c \\"import sys; sys.exit(0)\\""]\n')


def test_run_ci_refuses_without_state_then_runs_fresh(repo, tmp_path, monkeypatch, capsys):
    _project(repo, tmp_path)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    with pytest.raises(SystemExit) as ex:
        main(["run", "--repo", str(repo), "--ci", "--fake", "--max-tasks", "2", "--max-usd", "1"])
    assert ex.value.code == ci.EXIT_ERROR
    assert "--fresh" in capsys.readouterr().err
    assert not (repo / ".workgang" / "state.db").exists()   # a refused run must not leave an empty state behind
    with pytest.raises(SystemExit) as ex:
        main(["run", "--repo", str(repo), "--ci", "--fresh", "--fake", "--max-tasks", "2", "--max-usd", "1"])
    assert ex.value.code == ci.EXIT_DONE


def test_local_run_ignores_ci_env(repo, tmp_path, monkeypatch):
    """Inside some CI job, a plain `workgang run` behaves exactly as it does on a laptop."""
    _project(repo, tmp_path)
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("WORKGANG_CI", raising=False)
    main(["run", "--repo", str(repo), "--fake", "--mode", "unattended"])   # no caps, no state: no refusal, no exit


# ==== pull requests across one-shot runs (T68) ===============================================================
def test_one_shot_runs_follow_a_pull_request_until_it_merges(engine, repo, tmp_path):
    from test_engine import FakeGitHub
    from workgang.github import PrStatus
    _with_remote(repo, tmp_path)
    engine.config.data["git"]["land"] = "pr"
    engine.github = gh = FakeGitHub()
    engine.feedback_without_session = True
    engine.set_mode(Mode.UNATTENDED)
    capped(engine)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat")
    before = ci.snapshot(engine)
    run(engine.wait_idle())
    assert ci.outcome(engine, Mode.UNATTENDED, before).code == ci.EXIT_WAITING   # PR open: exit, don't wait

    # a CI-failure event: --pr runs only that task's fix, which pushes to the same PR
    gh.statuses.append(PrStatus(state="OPEN", head_sha="abc",
                                failed_checks=[{"name": "tests", "url": "https://x/actions/runs/1/job/2"}]))
    engine.store.update_task(t.id, session_id=None)   # a new runner: the session is gone
    other = engine.create_task(p.id, "Unrelated", "build", "fake: write other.txt o\nfake: commit o")

    async def follow():
        tid = await engine.poll_pr(7)
        await ci.finish_task(engine, tid)
    run(follow())
    assert engine.store.task(t.id).status == Status.PR_OPEN, engine.store.task(t.id).error
    assert engine.store.task(other.id).status in (Status.READY, Status.BLOCKED)   # --pr started nothing else

    # the next scheduled run sees it merged
    git(repo, "push", "origin", f"workgang/{t.id}:main")
    gh.statuses.append(PrStatus(state="MERGED", head_sha="abc"))
    run(engine.poll_prs(force=True))
    assert engine.store.task(t.id).status == Status.DONE


def test_run_with_fake_actually_uses_the_fake_runner(repo, tmp_path, monkeypatch):
    """`--fake` used to be lost when init_project reloaded the config, leaving tasks waiting for an API key."""
    from workgang.store import Store
    _project(repo, tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    main(["goal", "Smoke", "--no-plan", "--repo", str(repo)])
    main(["plan", "G1", "Smoke", "--no-plan", "--repo", str(repo)])
    main(["task", "P1", "First", "--body", "fake: write a.txt a\nfake: commit add a", "--repo", str(repo)])
    main(["run", "--repo", str(repo), "--fake", "--mode", "unattended"])
    assert Store(repo / ".workgang" / "state.db").task("T1").status == Status.DONE
