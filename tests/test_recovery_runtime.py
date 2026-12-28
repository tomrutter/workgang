"""Recovery at run time (T9; review section 5.4, part one): the process killed while an agent session runs, a
worktree missing or deleted by hand, a stale or unknown agent session id on resume, and the user's cancel at each
lifecycle stage (ready, running, needs_input, merging, pr_open). Part two (T10), at the end: SQLite busy, locked or
full, an expired sign-in and usage limits, the network during a session and during `gh` calls, and a full disk.

Each scenario checks the final task state, the git refs (main, the task branch, rollback tags, the remote branch), what
became of the worktree, the inbox and the event history (only legal transitions, plus the events that explain what
recovery did).

The process "dies" through ``fake: crash`` (or a wrapped engine method) raising ``faults.SimulatedCrash``, a
``BaseException`` nothing in the engine catches: the database and the repository stay exactly as a killed process
leaves them. A new ``Engine`` on the same repository and database then calls ``recover()``. The same ``FakeBackend``
instance goes to the new engine, standing for an agent whose transcripts survive on disk; ``strict_sessions`` and
``forget`` stand for transcripts that did not. No signals, no ``os.kill``, no case-sensitive paths: the tests run the
same on Windows and macOS."""
import asyncio
import copy
import errno
import json
import shutil
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
from conftest import git, run

from workgang import faults, merge, specs
from workgang import github as ghmod
from workgang import store as storemod
from workgang.engine import Engine
from workgang.faults import SimulatedCrash
from workgang.github import GitHubNetworkError, PrStatus
from workgang.gitops import GitError, _rm_readonly
from workgang.models import TRANSITIONS, InboxType, Mode, Status
from workgang.runner.fake import FakeRunner


@pytest.fixture(autouse=True)
def _disarm():
    faults.disarm()
    yield
    faults.disarm()


# ==== helpers ====================================================================================================
def plan_of(engine):
    g = engine.create_goal("Ship it", auto_plan=False)
    return engine.create_plan(g.id, "Main plan", with_planner=False)


def restart(engine, runner=None):
    """A new process: a new Engine on the same repository and database with the old configuration, then recover()."""
    e2 = Engine(engine.repo, runner=runner if runner is not None else engine.runner)
    e2.config.data = copy.deepcopy(engine.config.data)
    e2.github = engine.github
    e2.recover()
    return e2


async def _until_crash(engine, task_id):
    """Start the task and let its session run until the process dies."""
    await engine.tick()
    with pytest.raises(SimulatedCrash):
        await engine.running[task_id]


def crash_mid_session(engine, task_id):
    run(_until_crash(engine, task_id))
    assert engine.store.task(task_id).status == Status.RUNNING    # nothing recorded the end
    assert [r for r in engine.store.runs(task_id=task_id) if r["ended_at"] is None]


def rmtree(path):
    shutil.rmtree(path, onerror=_rm_readonly)


def branch_exists(repo, task_id):
    return git(repo, "branch", "--list", f"workgang/{task_id}") != ""


def statuses(engine, task_id):
    return [(e["prev_state"], e["new_state"], e["actor"]) for e in engine.store.events(task_id)
            if e["type"] == "status"]


def events(engine, task_id, type_, **match):
    return [e for e in engine.store.events(task_id)
            if e["type"] == type_ and all(e["data"].get(k) == v for k, v in match.items())]


def assert_history_legal(engine):
    for t in engine.store.tasks():
        for ev in engine.store.events(t.id):
            if ev["type"] == "status" and ev["prev_state"] and ev["prev_state"] != ev["new_state"]:
                assert Status(ev["new_state"]) in TRANSITIONS[Status(ev["prev_state"])], ev


def assert_disposed(engine, repo, task_id):
    """No worktree, no branch, no open inbox item, no open run, a clean checkout."""
    assert not engine.git.worktree_exists(task_id) and not engine.git.worktree_path(task_id).exists()
    assert not branch_exists(repo, task_id)
    assert engine.store.inbox(task_id=task_id) == []
    assert all(r["ended_at"] for r in engine.store.runs(task_id=task_id))
    assert git(repo, "status", "--porcelain") == ""
    assert_history_legal(engine)


def assert_landed(engine, repo, task_id, *files):
    assert engine.store.task(task_id).status == Status.DONE
    for f in files:
        assert (repo / f).exists(), f
    assert f"workgang/pre-{task_id}" in git(repo, "tag")
    assert_disposed(engine, repo, task_id)


# ==== the process killed while an agent session is running ======================================================
def test_killed_mid_session_resumes_after_restart(engine, repo):
    t = engine.create_task(plan_of(engine).id, "Feature", "build",
                           "fake: write src/a.txt a\nfake: commit add a\nfake: crash\nfake: write src/b.txt b")
    main_before = git(repo, "rev-parse", "main")
    crash_mid_session(engine, t.id)

    e2 = restart(engine)
    task = e2.store.task(t.id)
    assert task.status == Status.READY and task.session_id == f"fake-{t.id}-0"
    assert "Workgang restarted" in task.pending_message
    # the run the dead process left open is closed, and the history says why
    (r,) = e2.store.runs(task_id=t.id)
    assert r["ended_at"] and r["result"] == "interrupted"
    (gone,) = events(e2, t.id, "session", event="interrupted", by="restart")
    assert gone["run_id"] == r["id"] and gone["session_id"] == f"fake-{t.id}-0"
    assert statuses(e2, t.id)[-1] == ("running", "ready", "system")
    # the worktree and its committed work are kept for the resumed session
    assert e2.git.worktree_exists(t.id) and git(repo, "rev-parse", "main") == main_before
    assert "add a" in git(e2.git.worktree_path(t.id), "log", "--format=%s", "-1")

    run(e2.wait_idle())
    assert_landed(e2, repo, t.id, "src/a.txt", "src/b.txt")
    starts = events(e2, t.id, "run_start")
    assert [s["data"]["resume"] for s in starts] == [False, True]
    assert "Workgang restarted" in e2.runner.calls[-1]["message"]


def test_killed_while_a_live_question_waits_parks_the_task(engine, repo, monkeypatch):
    """The session died waiting (live) for an answer: after the restart the question stays in the inbox and the task
    waits for it (needs_input) instead of starting again and leaving the question orphaned."""
    engine.config.data["questions"]["live_wait_min_attended"] = 5
    t = engine.create_task(plan_of(engine).id, "Ask", "build",
                           "fake: ask Which colour?\nfake: write src/colour.txt chosen")
    real = engine._ask_live

    async def dying(task_id, bridge, questions, context, source):
        waiting = asyncio.ensure_future(real(task_id, bridge, questions, context, source))
        while not engine.store.inbox(task_id=task_id):
            await asyncio.sleep(0.01)
        waiting.cancel()
        raise SimulatedCrash("agent.session")

    monkeypatch.setattr(engine, "_ask_live", dying)
    crash_mid_session(engine, t.id)
    assert engine.store.inbox(task_id=t.id)[0].payload["live"] is True

    e2 = restart(engine)
    assert e2.store.task(t.id).status == Status.NEEDS_INPUT
    (item,) = e2.store.inbox(task_id=t.id)
    assert item.type == InboxType.QUESTION and item.payload["live"] is False
    assert statuses(e2, t.id)[-1] == ("running", "needs_input", "system")
    run(e2.wait_idle())
    assert e2.store.task(t.id).status == Status.NEEDS_INPUT    # nothing starts until the answer

    async def answer():
        await e2.respond(item.id, {"answers": {"q1": "Blue"}})
        await e2.wait_idle()

    run(answer())
    assert_landed(e2, repo, t.id, "src/colour.txt")
    assert "Blue" in (repo / ".workgang/context/decisions.md").read_text(encoding="utf-8")
    assert "The user answered" in e2.runner.calls[-1]["message"]


def test_killed_mid_session_and_worktree_deleted_meanwhile(engine, repo):
    t = engine.create_task(plan_of(engine).id, "Feature", "build",
                           "fake: write src/a.txt a\nfake: commit add a\nfake: crash\nfake: write src/b.txt b")
    crash_mid_session(engine, t.id)
    rmtree(engine.git.worktree_path(t.id))           # someone cleaned up while Workgang was down

    e2 = restart(engine)
    assert e2.store.task(t.id).status == Status.READY and branch_exists(repo, t.id)
    run(e2.wait_idle())
    (ev,) = events(e2, t.id, "reconcile", code="worktree_recreated")
    assert ev["data"]["branch_kept"] is True
    assert "worktree was missing" in e2.runner.calls[-1]["message"]
    assert_landed(e2, repo, t.id, "src/a.txt", "src/b.txt")


# ==== a worktree missing or deleted by hand ======================================================================
ASK_THEN_MORE = "fake: write src/a.txt a\nfake: commit add a\nfake: ask Go on?\nfake: write src/b.txt b"


def _to_question(engine):
    t = engine.create_task(plan_of(engine).id, "Feature", "build", ASK_THEN_MORE)
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.NEEDS_INPUT
    return t


def _answer(engine, task_id):
    async def go():
        (item,) = engine.store.inbox(task_id=task_id)
        await engine.respond(item.id, {"answers": {"q1": "yes"}})
        await engine.wait_idle()
    run(go())


def test_worktree_deleted_by_hand_is_recreated_from_its_branch(engine, repo):
    t = _to_question(engine)
    (engine.git.worktree_path(t.id) / "scratch.txt").write_text("uncommitted\n", encoding="utf-8")
    rmtree(engine.git.worktree_path(t.id))

    _answer(engine, t.id)
    (ev,) = events(engine, t.id, "reconcile", code="worktree_recreated")
    assert ev["data"]["branch_kept"] is True and ev["actor"] == "system"
    msg = engine.runner.calls[-1]["message"]
    assert "worktree was missing" in msg and "Uncommitted changes" in msg and "The user answered" in msg
    assert_landed(engine, repo, t.id, "src/a.txt", "src/b.txt")
    assert not (repo / "scratch.txt").exists()


def test_worktree_and_branch_deleted_by_hand_restart_from_main(engine, repo):
    t = _to_question(engine)
    rmtree(engine.git.worktree_path(t.id))
    git(repo, "worktree", "prune")
    git(repo, "branch", "-D", f"workgang/{t.id}")

    _answer(engine, t.id)
    (ev,) = events(engine, t.id, "reconcile", code="worktree_recreated")
    assert ev["data"]["branch_kept"] is False
    assert "earlier commits" in engine.runner.calls[-1]["message"]   # the session is told its work is gone
    # the scripted session does not redo its first steps, so only its later work lands: no lost-work surprise
    # beyond what the session was told
    assert_landed(engine, repo, t.id, "src/b.txt")
    assert not (repo / "src" / "a.txt").exists()


def test_half_deleted_worktree_folder_is_replaced(engine, repo):
    """The worktree's .git file is gone but some files are left (an interrupted delete): git refuses to add a worktree
    on a non-empty folder, so the leftovers are cleared first instead of the task failing."""
    t = _to_question(engine)
    wt = engine.git.worktree_path(t.id)
    (wt / ".git").unlink()
    assert wt.exists() and not engine.git.worktree_exists(t.id)

    _answer(engine, t.id)
    assert events(engine, t.id, "reconcile", code="worktree_recreated")
    assert_landed(engine, repo, t.id, "src/a.txt", "src/b.txt")


def test_redirected_git_file_found_after_a_restart_parks_the_task(engine, repo, tmp_path):
    """Security finding C1 (T115): while the task waits for an answer, its worktree's .git file is rewritten (as the
    Write tool would) to name a git directory planted inside the worktree. A new process, which knows the worktree
    only from the repository's own records, refuses it when the answer resumes the session: no session starts, no git
    runs on the planted directory, and the task is parked with one inbox item."""
    from test_engine import plant_gitdir
    t = _to_question(engine)
    wt = engine.git.worktree_path(t.id)
    marker = tmp_path / "hook-ran.txt"
    evil = plant_gitdir(wt / "evilgit", repo, marker, config=f"\tworktree = {tmp_path.as_posix()}\n")
    (wt / ".git").unlink()                    # git for Windows hides .git files; mode "w" can't open a hidden file
    (wt / ".git").write_text(f"gitdir: {evil.as_posix()}\n", encoding="utf-8", newline="\n")
    calls, planted = len(engine.runner.calls), git(evil, "rev-parse", "planted")

    e2 = restart(engine)
    assert e2.store.task(t.id).status == Status.NEEDS_INPUT
    _answer(e2, t.id)
    task = e2.store.task(t.id)
    assert task.status == Status.ERROR
    (item,) = e2.store.inbox(task_id=t.id)
    assert item.payload["kind"] == "worktree_tampered" and str(wt) in item.payload["worktree"]
    assert events(e2, t.id, "worktree_tampered")
    assert len(e2.runner.calls) == calls                 # the session never started
    assert not marker.exists() and git(evil, "rev-parse", "planted") == planted
    assert "src/b.txt" not in git(repo, "log", "main", "--name-only")
    assert_history_legal(e2)
    # cancelling still cleans up: the worktree is removed from the repository's side, without git in it
    run(e2.task_action(t.id, "cancel"))
    run(e2.wait_idle())
    assert not wt.exists() and not marker.exists()


# ==== a stale or unknown agent session id on resume =============================================================
def test_unknown_session_on_resume_starts_a_fresh_session(engine, repo):
    fake = FakeRunner(strict_sessions=True)
    e = restart(engine, fake)
    t = _to_question(e)
    old = e.store.task(t.id).session_id
    fake.forget(old)                                  # the agent lost the transcript

    _answer(e, t.id)
    lost = [r for r in e.store.runs(task_id=t.id) if r["result"] == "session_lost"]
    assert len(lost) == 1 and lost[0]["session_id"] == old
    (ev,) = events(e, t.id, "reconcile", code="session_lost")
    assert ev["data"]["session_id"] == old
    starts = [s["data"] for s in events(e, t.id, "run_start")]
    assert [s["resume"] for s in starts] == [False, True, False] and starts[-1]["session_lost"] is True
    stale_call, fresh_call = fake.calls[-2:]
    assert stale_call["stale"] == old and "stale" not in fresh_call
    # a fresh session gets the full briefing, with what happened meanwhile
    assert "Feature" in fresh_call["message"] and "The user answered" in fresh_call["message"]
    assert len(fresh_call["message"]) > len(stale_call["message"])
    assert e.store.task(t.id).status == Status.DONE and e.store.task(t.id).error == ""
    assert events(e, t.id, "session", event="failed", code="session_not_found")   # the refusal is in the history
    assert_landed(e, repo, t.id, "src/b.txt")


def test_unknown_session_after_a_restart_on_another_machine(engine, repo):
    """Killed mid-session; the new process's agent has none of the old transcripts."""
    fake = FakeRunner(strict_sessions=True)
    e1 = restart(engine, fake)
    t = e1.create_task(plan_of(e1).id, "Feature", "build",
                       "fake: write src/a.txt a\nfake: commit add a\nfake: crash\nfake: write src/b.txt b")
    crash_mid_session(e1, t.id)
    fake.known.clear()

    e2 = restart(e1, fake)
    run(e2.wait_idle())
    assert events(e2, t.id, "reconcile", code="session_lost")
    assert "Workgang restarted" in fake.calls[-1]["message"]       # the pending note goes into the fresh briefing
    assert_landed(e2, repo, t.id, "src/a.txt", "src/b.txt")


class RaisingResume(FakeRunner):
    """A backend whose resume() itself raises for a session it doesn't know."""

    async def resume(self, ref, message, spec, host):
        if ref not in self.known:
            raise RuntimeError(f"Session not found: {ref}")
        return await super().resume(ref, message, spec, host)


def test_resume_that_raises_for_an_unknown_session_starts_fresh(engine, repo):
    fake = RaisingResume()
    e = restart(engine, fake)
    t = _to_question(e)
    fake.forget(e.store.task(t.id).session_id)
    _answer(e, t.id)
    assert events(e, t.id, "reconcile", code="session_lost")
    assert [r["result"] for r in e.store.runs(task_id=t.id)].count("session_lost") == 1
    assert_landed(e, repo, t.id, "src/b.txt")


def test_other_failures_of_a_resumed_session_are_not_mistaken_for_a_lost_session(engine, repo):
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: ask Go on?\nfake: fail tests are red")
    run(engine.wait_idle())
    _answer(engine, t.id)
    task = engine.store.task(t.id)
    assert task.status == Status.ERROR and "tests are red" in task.error
    assert task.session_id == f"fake-{t.id}-0"
    assert not events(engine, t.id, "reconcile", code="session_lost")
    assert engine.git.worktree_exists(t.id)                       # kept for the retry
    (item,) = engine.store.inbox(task_id=t.id)
    assert item.type == InboxType.ERROR
    assert_history_legal(engine)


# ==== the user's cancel at each lifecycle stage ===================================================================
def assert_no_work_on_main(repo, main_before):
    """main moved only for Workgang's own records (task specs, decisions), never with the task's work."""
    assert git(repo, "merge-base", "--is-ancestor", main_before, "main") == ""
    changed = git(repo, "diff", "--name-only", main_before, "main").splitlines()
    assert all(f.startswith(".workgang/") for f in changed), changed


def _assert_cancelled(engine, repo, task_id, main_before, prev):
    assert engine.store.task(task_id).status == Status.CANCELLED
    assert_no_work_on_main(repo, main_before)
    assert f"workgang/pre-{task_id}" not in git(repo, "tag")
    last = [s for s in statuses(engine, task_id) if s[1] == "cancelled"]
    assert last == [(prev, "cancelled", "user")]
    assert_disposed(engine, repo, task_id)


def test_cancel_when_ready(engine, repo):
    engine.set_mode(Mode.PAUSED)
    t = engine.create_task(plan_of(engine).id, "Feature", "build")
    engine.refresh()
    assert engine.store.task(t.id).status == Status.READY
    before = git(repo, "rev-parse", "main")
    run(engine.task_action(t.id, "cancel"))
    _assert_cancelled(engine, repo, t.id, before, "ready")
    assert not engine.store.runs(task_id=t.id)


def test_cancel_when_ready_after_a_restart_removes_the_kept_worktree(engine, repo):
    t = engine.create_task(plan_of(engine).id, "Feature", "build",
                           "fake: write src/a.txt a\nfake: commit add a\nfake: crash")
    before = git(repo, "rev-parse", "main")
    crash_mid_session(engine, t.id)
    e2 = restart(engine)
    e2.set_mode(Mode.PAUSED)
    assert e2.store.task(t.id).status == Status.READY and e2.git.worktree_exists(t.id)
    run(e2.task_action(t.id, "cancel"))
    _assert_cancelled(e2, repo, t.id, before, "ready")


def test_cancel_while_running(engine, repo):
    t = engine.create_task(plan_of(engine).id, "Slow", "build",
                           "fake: write src/a.txt a\nfake: commit add a\nfake: sleep 20")
    before = git(repo, "rev-parse", "main")

    async def go():
        await engine.tick()
        while not events(engine, t.id, "session", event="started"):
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        await engine.task_action(t.id, "cancel")
        await engine.wait_idle()

    run(go())
    _assert_cancelled(engine, repo, t.id, before, "running")
    (r,) = engine.store.runs(task_id=t.id)
    assert r["result"] == "cancelled"
    assert events(engine, t.id, "session", event="interrupted", by="user")
    assert t.id not in engine.running and t.id not in engine.sessions
    assert not (repo / "src" / "a.txt").exists()


def test_cancel_while_waiting_for_input(engine, repo):
    before = git(repo, "rev-parse", "main")
    t = _to_question(engine)
    (item,) = engine.store.inbox(task_id=t.id)
    run(engine.task_action(t.id, "cancel"))
    _assert_cancelled(engine, repo, t.id, before, "needs_input")
    closed = engine.store.inbox_item(item.id)
    assert not closed.open and closed.response == {"closed": "cancel"}
    with pytest.raises(ValueError):
        run(engine.respond(item.id, {"answers": {"q1": "late"}}))


def test_cancel_after_the_worktree_was_deleted_by_hand_deletes_the_branch(engine, repo):
    before = git(repo, "rev-parse", "main")
    t = _to_question(engine)
    rmtree(engine.git.worktree_path(t.id))
    assert branch_exists(repo, t.id)
    run(engine.task_action(t.id, "cancel"))
    _assert_cancelled(engine, repo, t.id, before, "needs_input")
    # reopened, it starts from main, not from the cancelled work
    engine.set_mode(Mode.PAUSED)
    run(engine.task_action(t.id, "reopen"))
    assert engine.store.task(t.id).status == Status.READY and not branch_exists(repo, t.id)


def test_restart_deletes_the_branch_a_dead_cancel_left_behind(engine, repo):
    """The process died between the cancel's status change and its clean-up: the worktree is an orphan (pruned) and
    the branch is deleted by recover(), with a reconcile event."""
    before = git(repo, "rev-parse", "main")
    t = _to_question(engine)
    engine.store.close_inbox_for(t.id, "cancel")
    engine.store.set_status(t.id, Status.CANCELLED, actor="user", reason="the user chose cancel")

    e2 = restart(engine)
    (ev,) = events(e2, t.id, "reconcile", code="branch_deleted")
    assert ev["data"]["branch"] == f"workgang/{t.id}"
    _assert_cancelled(e2, repo, t.id, before, "needs_input")


def test_cancel_while_merging(engine, repo, monkeypatch):
    """The cancel arrives while the gate runs: honoured at the next step boundary, before the compare-and-swap."""
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write src/f.txt f\nfake: commit add f")
    before = git(repo, "rev-parse", "main")
    got = {}
    real = engine.git.run_gate

    def gate(task_id, *a, **k):
        res = real(task_id, *a, **k)
        got["during"] = engine.store.task(task_id).status
        fut = asyncio.run_coroutine_threadsafe(engine.task_action(task_id, "cancel"), got["loop"])
        got["after"] = fut.result(timeout=30).status
        return res

    monkeypatch.setattr(engine.git, "run_gate", gate)

    async def go():
        got["loop"] = asyncio.get_running_loop()
        await engine.wait_idle()

    run(go())
    assert got["during"] == Status.MERGING and got["after"] == Status.MERGING    # requested, honoured later
    _assert_cancelled(engine, repo, t.id, before, "merging")
    (op,) = engine.store.merge_ops(t.id)
    assert op["state"] == "ABORTED" and op["finished_at"] and op["cancel_requested"]
    assert not (repo / "src" / "f.txt").exists()


class FakeGitHub:
    def __init__(self):
        self.prs: dict[str, int] = {}
        self.statuses: list[PrStatus] = []

    def create_pr(self, branch, base, title, body, draft=False):
        number = self.prs.setdefault(branch, 7 + len(self.prs))
        return number, f"https://github.com/o/r/pull/{number}"

    def status(self, number):
        return self.statuses.pop(0) if self.statuses else PrStatus(state="OPEN", head_sha="x")

    def failed_log(self, url, max_chars=6000):
        return ""


@pytest.mark.parametrize("action", ["cancel", "reject"])
def test_cancel_or_reject_with_the_pull_request_open(engine, repo, tmp_path, action):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-u", "origin", "main")
    engine.config.data["git"]["land"] = "pr"
    engine.github = FakeGitHub()
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write src/f.txt f\nfake: commit add f")
    before = git(repo, "rev-parse", "main")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.PR_OPEN
    assert git(origin, "branch", "--list", f"workgang/{t.id}") != ""

    run(engine.task_action(t.id, action))
    final = Status.CANCELLED if action == "cancel" else Status.REJECTED
    assert engine.store.task(t.id).status == final
    assert [s for s in statuses(engine, t.id) if s[1] == final] == [("pr_open", str(final), "user")]
    assert_no_work_on_main(repo, before)
    assert "src/f.txt" not in git(origin, "ls-tree", "-r", "--name-only", "main").splitlines()
    # the pushed branch is deleted, which closes the pull request: nobody can merge the abandoned work
    assert git(origin, "branch", "--list", f"workgang/{t.id}") == ""
    (ev,) = events(engine, t.id, "pr", state="abandoned")
    assert ev["data"]["number"] == 7 and ev["actor"] == "user"
    (op,) = engine.store.merge_ops(t.id)
    assert op["state"] == "ABORTED" and op["finished_at"]
    assert_disposed(engine, repo, t.id)
    run(engine.poll_prs(force=True))                  # a later poll leaves the task alone
    assert engine.store.task(t.id).status == final


# ==== T10: SQLite busy or full, sign-in and usage limits, the network, a full disk ================================
# Review section 5.4, part two. The faults are injected: a second SQLite connection holding the write lock (a real
# SQLITE_BUSY), store methods that raise "database or disk is full", spec writes that raise ENOSPC, a fake `gh` whose
# calls fail like an unreachable GitHub, and fake sessions that fail with structured codes. No real network.


@pytest.fixture
def quick_busy(engine, monkeypatch):
    """Short busy waits: 20 ms of SQLite's own timeout, then three quick retries."""
    monkeypatch.setattr(storemod, "BUSY_RETRY_DELAYS", (0.02, 0.05, 0.1))
    monkeypatch.setattr(storemod, "BUSY_RETRY_MIN_S", 0.0)
    engine.store.db.execute("PRAGMA busy_timeout = 20")
    return engine


def write_lock(engine):
    """Another process's connection holding the database's write lock until ``.execute("ROLLBACK")``."""
    other = sqlite3.connect(engine.store.path, isolation_level=None, check_same_thread=False, timeout=5)
    other.execute("BEGIN IMMEDIATE")
    return other


def runs_of(engine, task_id):
    return [r["result"] for r in sorted(engine.store.runs(task_id=task_id), key=lambda r: r["id"])]


def assert_clean_finish(engine, repo, task_id, *files):
    assert_landed(engine, repo, task_id, *files)
    task = engine.store.task(task_id)
    assert task.fix_attempts == 0 and task.error == ""
    assert not [s for s in statuses(engine, task_id) if s[1] == "error"]   # never burned through an error


# ---- SQLite busy or locked ---------------------------------------------------------------------------------------
def test_busy_database_is_waited_for_and_the_write_retried(quick_busy, repo, monkeypatch):
    engine = quick_busy
    monkeypatch.setattr(storemod, "BUSY_RETRY_DELAYS", (0.3, 1.0, 2.0))   # room for the release below on slow CI
    p = plan_of(engine)
    other = write_lock(engine)
    before = storemod.busy_retries

    def release():   # the other writer finishes once our first attempt has hit the lock, however slow the runner
        end = time.monotonic() + 30
        while storemod.busy_retries == before and time.monotonic() < end:
            time.sleep(0.005)
        other.execute("ROLLBACK")
    threading.Thread(target=release, daemon=True).start()
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/a.txt a")
    assert storemod.busy_retries > before                    # SQLite's own timeout ran out; the retry got through
    run(engine.wait_idle())
    assert_clean_finish(engine, repo, t.id, "src/a.txt")
    other.close()


def test_a_write_still_busy_after_its_retries_raises_and_changes_nothing(quick_busy):
    engine = quick_busy
    p = plan_of(engine)
    other = write_lock(engine)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        engine.create_task(p.id, "Feature", "build")
    other.execute("ROLLBACK")
    other.close()
    assert engine.store.tasks() == []                      # the transaction was rolled back whole


def test_scheduler_loop_survives_a_locked_database(quick_busy, repo, caplog):
    engine = quick_busy
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write src/a.txt a")
    engine.refresh()
    other = write_lock(engine)

    async def go():
        loop = asyncio.ensure_future(engine.loop(interval=0.02))
        await asyncio.sleep(0.6)
        assert not loop.done()                              # every tick failed, the loop carried on
        assert engine.store.task(t.id).status == Status.READY and not engine.running
        other.execute("ROLLBACK")
        end = time.monotonic() + 30
        while engine.store.task(t.id).status != Status.DONE and time.monotonic() < end:
            await asyncio.sleep(0.05)
        assert not loop.done()
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        await engine.wait_idle()

    run(go())
    other.close()
    assert "tick failed" in caplog.text
    assert_clean_finish(engine, repo, t.id, "src/a.txt")


def _lock_when_result_arrives(engine, monkeypatch, lock):
    """The database stops taking writes just as the session's result is being recorded (once)."""
    real = engine._handle_result
    state = {"done": False}

    async def handle(task_id, bridge, result):
        if not state["done"]:
            state["done"] = True
            lock()
        await real(task_id, bridge, result)

    monkeypatch.setattr(engine, "_handle_result", handle)


def test_session_result_lost_to_a_locked_database_is_reclaimed(quick_busy, repo, monkeypatch):
    engine = quick_busy
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write src/a.txt a\nfake: commit add a")
    holder = {}
    _lock_when_result_arrives(engine, monkeypatch, lambda: holder.setdefault("other", write_lock(engine)))

    async def until_lost():
        await engine.tick()
        await asyncio.gather(*engine.running.values(), return_exceptions=True)

    run(until_lost())
    # nothing crashed: the task is remembered, not left running with nothing behind it until a restart
    assert engine.store.task(t.id).status == Status.RUNNING and t.id not in engine.running
    assert t.id in engine._reclaim and "locked" in engine._reclaim[t.id]
    engine._reclaim_runs()                                 # still locked: tried again later, nothing raised
    assert engine.store.task(t.id).status == Status.RUNNING
    holder["other"].execute("ROLLBACK")
    holder["other"].close()

    run(engine.wait_idle())
    assert not engine._reclaim
    (ev,) = events(engine, t.id, "reconcile", code="storage_error")
    assert "locked" in ev["data"]["error"]
    assert ("running", "ready", "system") in statuses(engine, t.id)
    assert runs_of(engine, t.id) == ["completed", "completed"]   # the first run's end was written before the lock
    assert "could not record the end of your last run" in engine.runner.calls[-1]["message"]
    assert engine.store.inbox(task_id=t.id) == []
    assert_clean_finish(engine, repo, t.id, "src/a.txt")


# ---- the database or the disk full -------------------------------------------------------------------------------
def test_full_database_at_the_end_of_a_session_is_reclaimed(engine, repo, monkeypatch):
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write src/a.txt a\nfake: commit add a")
    full = {"on": False}
    for name in ("emit", "update_task", "add_inbox"):
        real = getattr(engine.store, name)

        def refusing(*a, _real=real, **kw):
            if full["on"]:
                raise sqlite3.OperationalError("database or disk is full")
            return _real(*a, **kw)

        monkeypatch.setattr(engine.store, name, refusing)
    _lock_when_result_arrives(engine, monkeypatch, lambda: full.update(on=True))

    async def until_lost():
        await engine.tick()
        await asyncio.gather(*engine.running.values(), return_exceptions=True)

    run(until_lost())
    assert engine.store.task(t.id).status == Status.RUNNING and "disk is full" in engine._reclaim[t.id]
    engine._reclaim_runs()                                 # still full: tried again later, nothing half-written
    assert engine.store.task(t.id).status == Status.RUNNING and not events(engine, t.id, "reconcile")
    full["on"] = False                                     # space freed

    run(engine.wait_idle())
    (ev,) = events(engine, t.id, "reconcile", code="storage_error")
    assert "disk is full" in ev["data"]["error"]
    assert_clean_finish(engine, repo, t.id, "src/a.txt")


def test_spec_file_write_fails_when_adding_a_task(engine, repo, monkeypatch):
    p = plan_of(engine)
    before = git(repo, "rev-parse", "main")
    real = specs._write

    def no_space(path, text):
        raise OSError(errno.ENOSPC, "No space left on device", str(path))

    monkeypatch.setattr(specs, "_write", no_space)
    with pytest.raises(OSError, match="nothing was added"):
        engine.create_task(p.id, "Feature", "build")
    assert engine.store.tasks() == []                       # no task without its spec file
    assert git(repo, "rev-parse", "main") == before and git(repo, "status", "--porcelain") == ""
    (warn,) = [json.loads(r[0]) for r in engine.store.db.execute("SELECT data FROM events WHERE type='warning'")]
    assert warn["code"] == "spec_write_failed" and "No space left" in warn["text"]

    monkeypatch.setattr(specs, "_write", real)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/a.txt a")
    run(engine.wait_idle())
    assert_clean_finish(engine, repo, t.id, "src/a.txt")


def test_a_busy_git_while_handling_the_result_retries_the_task_not_errors_it(engine, repo, monkeypatch):
    """A file still held open by another process (Windows) makes a git call fail while the session's result is
    handled: the task goes back to ready and finishes on the next run, at most three times before an error."""
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write src/a.txt a")
    real = engine._handle_result
    calls = {"n": 0}

    async def busy_once(task_id, bridge, result):
        calls["n"] += 1
        if calls["n"] == 1:
            raise GitError("git rev-parse HEAD failed (128): warning: unable to access 'C:/x/.gitattributes': "
                           "Permission denied")
        return await real(task_id, bridge, result)

    monkeypatch.setattr(engine, "_handle_result", busy_once)
    run(engine.wait_idle())
    assert calls["n"] == 2
    assert_clean_finish(engine, repo, t.id, "src/a.txt")
    assert events(engine, t.id, "reconcile", code="storage_error")

    u = engine.create_task(plan_of(engine).id, "Other", "build", "fake: write src/b.txt b")

    async def always_busy(task_id, bridge, result):
        raise GitError("unable to access 'C:/x/config': Permission denied")

    monkeypatch.setattr(engine, "_handle_result", always_busy)
    run(engine.wait_idle())
    assert engine.store.task(u.id).status == Status.ERROR      # three retries, then an error to look at


def test_spec_file_write_fails_when_a_task_finishes(engine, repo, monkeypatch):
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write src/a.txt a")
    real = specs.write_task

    def no_space_when_done(repo_, task):
        if task.status == Status.DONE:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(repo_, task)

    monkeypatch.setattr(specs, "write_task", no_space_when_done)
    run(engine.wait_idle())
    # the work landed and the task is done; only its spec file (with the outcome) is behind
    assert_clean_finish(engine, repo, t.id, "src/a.txt")
    assert engine.store.get_setting("specs_unwritten") == [t.id]
    (warn,) = events(engine, t.id, "warning", code="spec_write_failed")
    spec = specs.task_path(repo, t.plan_id, t.id)
    assert "Fake outcome" not in spec.read_text(encoding="utf-8")

    run(engine.tick())                                     # still no space: kept for later
    assert engine.store.get_setting("specs_unwritten") == [t.id]
    monkeypatch.setattr(specs, "write_task", real)
    run(engine.tick())
    assert engine.store.get_setting("specs_unwritten") == []
    assert "Fake outcome" in spec.read_text(encoding="utf-8")
    assert git(repo, "status", "--porcelain") == ""        # written and committed on main
    assert "spec files written" in git(repo, "log", "--format=%s", "-1")
    assert events(engine, t.id, "reconcile", code="spec_written")


def test_spec_commit_fails_on_a_full_disk_and_is_retried(engine, repo, monkeypatch):
    """T91: the spec file was written but git could not commit it (the disk filled up between the two): the file
    is queued like an unwritten one, and committed once git can write again, never left staged on main."""
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write src/a.txt a")
    real = engine.git.commit_paths_on_main
    full = {"on": True}

    def commit(paths, message):
        if full["on"] and "done" in message:
            raise GitError("git commit failed (128): fatal: unable to write file: No space left on device")
        if full["on"] and "after a write error" in message:
            raise GitError("git commit failed (128): error: unable to write file .workgang/x.md")
        return real(paths, message)

    monkeypatch.setattr(engine.git, "commit_paths_on_main", commit)
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    assert engine.store.get_setting("specs_unwritten") == [t.id]
    run(engine.tick())                                     # git still refuses: kept for later
    assert engine.store.get_setting("specs_unwritten") == [t.id]
    full["on"] = False
    run(engine.tick())
    assert engine.store.get_setting("specs_unwritten") == []
    assert git(repo, "status", "--porcelain") == ""
    assert "Fake outcome" in git(repo, "show", f"main:.workgang/plans/{t.plan_id}/tasks/{t.id}.md")


def test_worktree_creation_on_a_full_disk_puts_the_task_back_not_in_error(engine, repo, monkeypatch):
    """T91: git cannot create the worktree because the disk is full. That is not the task's fault: it goes back
    to ready (no error, no inbox item) and starts once there is room."""
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write src/a.txt a")
    real = engine.git.create_worktree
    full = {"on": True}

    def create(task_id):
        if full["on"]:
            raise GitError("git worktree add failed (128): fatal: sha1 file 'index.lock' write error. "
                           "Out of diskspace")
        return real(task_id)

    monkeypatch.setattr(engine.git, "create_worktree", create)
    run(engine.tick())
    assert engine.store.task(t.id).status == Status.RUNNING and t.id in engine._reclaim
    assert not engine.store.inbox(task_id=t.id)
    full["on"] = False
    run(engine.wait_idle())                                # reclaimed: ready again, then started
    assert_clean_finish(engine, repo, t.id, "src/a.txt")
    assert events(engine, t.id, "reconcile", code="storage_error")


def test_fail_is_all_or_nothing(engine, monkeypatch):
    """T91: an error status is never recorded without its inbox item (a full disk between the two writes)."""
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write src/a.txt a")

    def full(*a, **k):
        raise sqlite3.OperationalError("database or disk is full")

    engine.store.set_status(t.id, Status.READY)
    engine.store.set_status(t.id, Status.RUNNING)
    monkeypatch.setattr(engine.store, "add_inbox", full)
    with pytest.raises(sqlite3.OperationalError):
        engine._fail(t.id, "boom")
    assert engine.store.task(t.id).status == Status.RUNNING


# ---- the network, during a session -------------------------------------------------------------------------------
def test_network_drop_during_a_session_is_retried_without_a_fix_attempt(engine, repo):
    engine.config.data.setdefault("limits", {})["session_retry_s"] = [0, 0, 0]
    t = engine.create_task(plan_of(engine).id, "Feature", "build",
                           "fake: write src/a.txt a\nfake: commit add a\nfake: network\nfake: disconnect\n"
                           "fake: write src/b.txt b")
    run(engine.wait_idle())
    assert_clean_finish(engine, repo, t.id, "src/a.txt", "src/b.txt")
    assert runs_of(engine, t.id) == ["network", "network", "completed"]
    # one failure reported by the backend as an event, one raised by its transport: both are "network"
    fails = events(engine, t.id, "session", event="failed")
    assert [f["data"]["code"] for f in fails] == ["network", "network"]
    assert "ConnectionResetError" in fails[1]["data"]["message"]
    assert [e["data"]["attempt"] for e in events(engine, t.id, "session_retry")] == [1, 2]
    assert [s for s in statuses(engine, t.id) if s[1] == "ready"][-2:] == [("running", "ready", "backend")] * 2
    starts = events(engine, t.id, "run_start")
    assert [s["data"]["resume"] for s in starts] == [False, True, True]   # the session is kept
    assert engine.store.get_setting(f"session_retry:{t.id}") is None     # the count starts again next time


def test_network_retry_waits_for_its_delay(engine, repo):
    engine.config.data.setdefault("limits", {})["session_retry_s"] = [60, 60, 60]
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: network\nfake: write src/a.txt a")
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.READY and task.session_id
    r = engine.schedule().reasons[t.id]
    assert r["rule"] == "retry_wait" and 50 < r["detail"]["until"] - time.time() <= 60
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.READY     # nothing starts before the delay
    got = engine.store.get_setting(f"session_retry:{t.id}")
    engine.store.set_setting(f"session_retry:{t.id}", {**got, "retry_at": time.time() - 1})   # the minute passes
    run(engine.wait_idle())
    assert_clean_finish(engine, repo, t.id, "src/a.txt")


def test_network_down_gives_up_after_three_retries(engine, repo):
    engine.config.data.setdefault("limits", {})["session_retry_s"] = [0, 0, 0]
    t = engine.create_task(plan_of(engine).id, "Feature", "build",
                           "fake: network\nfake: network\nfake: network\nfake: network\nfake: write src/a.txt a")
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.ERROR and task.fix_attempts == 0 and "dropped 4 times" in task.error
    assert runs_of(engine, t.id) == ["network"] * 4
    assert [e["data"]["attempt"] for e in events(engine, t.id, "session_retry")] == [1, 2, 3]
    (item,) = engine.store.inbox(task_id=t.id)
    assert item.type == InboxType.ERROR and item.payload["kind"] == "network" and item.payload["attempts"] == 4
    assert statuses(engine, t.id)[-1] == ("running", "error", "backend")

    run(engine.respond(item.id, {"action": "retry"}))        # the network is back
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE and engine.store.task(t.id).fix_attempts == 0
    assert_landed(engine, repo, t.id, "src/a.txt")


# ---- the network, during `gh` calls ------------------------------------------------------------------------------
def _pr_mode(engine, repo, tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-u", "origin", "main")
    engine.config.data["git"]["land"] = "pr"
    return origin


UNREACHABLE = ("error connecting to api.github.com\n"
               "check your internet connection or https://githubstatus.com")


def test_github_unreachable_when_opening_the_pull_request_is_retried(engine, repo, tmp_path, monkeypatch):
    """The real ``GitHubCli`` with a ``gh`` that can't reach GitHub the first time (Go's "error connecting to"): a
    retryable failure that uses no fix attempt, not a fatal merge error."""
    _pr_mode(engine, repo, tmp_path)
    monkeypatch.setattr(merge, "RETRY_DELAYS", (0.0, 0.0, 0.0))
    calls = []

    def gh_run(argv, **kw):
        args = list(argv[1:])
        calls.append(args)
        if args[:2] == ["pr", "list"]:
            if sum(1 for c in calls if c[:2] == ["pr", "list"]) == 1:
                return subprocess.CompletedProcess(argv, 1, "", UNREACHABLE)
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        if args[:2] == ["pr", "create"]:
            return subprocess.CompletedProcess(argv, 0, "https://github.com/o/r/pull/9\n", "")
        return subprocess.CompletedProcess(argv, 1, "", f"unexpected gh call {args}")

    monkeypatch.setattr(ghmod, "subprocess", SimpleNamespace(run=gh_run, TimeoutExpired=subprocess.TimeoutExpired))
    engine.github = ghmod.GitHubCli(repo, gh="gh")
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write src/f.txt f\nfake: commit add f")
    run(engine.wait_idle())

    task = engine.store.task(t.id)
    assert task.status == Status.PR_OPEN and task.pr_number == 9 and task.fix_attempts == 0
    first, second = engine.store.merge_ops(t.id)
    assert first["state"] == "FAILED_RETRYABLE" and "temporarily unavailable" in first["error"]
    assert "error connecting to api.github.com" in first["error"]
    assert second["state"] == "AWAITING_PR" and second["attempt"] == 1
    assert engine.store.inbox(task_id=t.id) == []
    assert not [s for s in statuses(engine, t.id) if s[1] == "error"]
    assert_history_legal(engine)


def test_gh_network_errors_are_classified(monkeypatch):
    cli = ghmod.GitHubCli(".", gh="gh")

    def gh_failing(err):
        monkeypatch.setattr(ghmod, "subprocess", SimpleNamespace(
            run=lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", err),
            TimeoutExpired=subprocess.TimeoutExpired))

    for err in (UNREACHABLE, 'Post "https://api.github.com/graphql": dial tcp: lookup api.github.com: no such host',
                "read tcp 10.0.0.2:5555->140.82.112.6:443: read: connection reset by peer", "HTTP 502: Bad Gateway"):
        gh_failing(err)
        with pytest.raises(GitHubNetworkError) as got:
            cli.create_pr("b", "main", "t", "body")
        assert merge.is_transient(got.value), err
    gh_failing("HTTP 422: Validation Failed")
    with pytest.raises(ghmod.GitHubError) as got:
        cli.create_pr("b", "main", "t", "body")
    assert not isinstance(got.value, GitHubNetworkError) and not merge.is_transient(got.value)


class FlakyGitHub(FakeGitHub):
    def __init__(self, failures):
        super().__init__()
        self.failures = failures

    def status(self, number):
        if self.failures:
            self.failures -= 1
            raise GitHubNetworkError(f"gh pr view {number} failed: GitHub is temporarily unavailable from here "
                                     f"(network error): {UNREACHABLE}")
        return super().status(number)


def test_github_unreachable_while_polling_keeps_the_pull_request_open(engine, repo, tmp_path):
    origin = _pr_mode(engine, repo, tmp_path)
    engine.github = gh = FlakyGitHub(failures=0)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write src/f.txt f\nfake: commit add f")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.PR_OPEN

    gh.failures = 3
    for _ in range(3):                                     # three polls while GitHub can't be reached
        run(engine.tick())
        run(engine.poll_prs(force=True))
    assert engine.store.task(t.id).status == Status.PR_OPEN and engine.store.inbox(task_id=t.id) == []
    (warn,) = events(engine, t.id, "warning", code="gh_failed")   # once in the history, not once per poll
    assert warn["data"]["transient"] is True and "temporarily unavailable" in warn["data"]["text"]

    git(repo, "push", "origin", f"workgang/{t.id}:main")   # merged on GitHub meanwhile
    gh.statuses.append(PrStatus(state="MERGED", head_sha="x"))
    run(engine.poll_prs(force=True))
    assert events(engine, t.id, "warning", code="gh_recovered")
    assert engine.store.task(t.id).status == Status.DONE and engine.store.task(t.id).fix_attempts == 0
    assert "src/f.txt" in git(origin, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert_history_legal(engine)


# ---- the structured session_not_found code, and the text fallback ------------------------------------------------
class UnclassifiedLostSession(FakeRunner):
    """A backend that reports an unknown session only in words (code backend_error), like a CLI agent might."""

    async def resume(self, ref, message, spec, host):
        if ref not in self.known:
            from workgang.runner.protocol import StreamSession

            async def lost(s):
                s.fail("backend_error", f"Error: No conversation found with session ID: {ref}")
            return StreamSession(lost, backend=self.name, host=host, ref=ref, resumed=True)
        return await super().resume(ref, message, spec, host)


def test_unknown_session_reported_only_in_words_still_starts_fresh(engine, repo):
    fake = UnclassifiedLostSession()
    e = restart(engine, fake)
    t = _to_question(e)
    fake.forget(e.store.task(t.id).session_id)
    _answer(e, t.id)
    assert events(e, t.id, "session", event="failed", code="backend_error")
    assert events(e, t.id, "reconcile", code="session_lost")
    assert_landed(e, repo, t.id, "src/b.txt")


def test_immediate_busy_errors_are_retried_for_a_minimum_time(monkeypatch):
    """Some busy errors come back without SQLite's busy handler waiting (seen on Windows with three writers): they
    must not use up the retries in a moment."""
    monkeypatch.setattr(storemod, "BUSY_RETRY_DELAYS", (0.001, 0.002))
    monkeypatch.setattr(storemod, "BUSY_RETRY_MIN_S", 0.2)
    start = time.monotonic()

    def flaky():
        if time.monotonic() - start < 0.1:
            raise sqlite3.OperationalError("database is locked")
        return "ok"
    assert storemod._retrying(flaky) == "ok"

    def always():
        raise sqlite3.OperationalError("database is locked")
    t0 = time.monotonic()
    with pytest.raises(sqlite3.OperationalError):
        storemod._retrying(always)
    assert 0.2 <= time.monotonic() - t0 < 5
    with pytest.raises(sqlite3.OperationalError, match="disk is full"):      # never retried
        storemod._retrying(lambda: (_ for _ in ()).throw(sqlite3.OperationalError("database or disk is full")))
