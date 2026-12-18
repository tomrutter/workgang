"""Durable merge operations (T6): the record of each op, its states and SHAs, retries and cancel; reconciling
open operations on restart (T7)."""
import contextlib
import copy
import itertools
import subprocess

import pytest
from conftest import git, run

from workgang import merge
from workgang.engine import Engine
from workgang.gitops import GitError
from workgang.merge import OpState as S
from workgang.models import Status
from workgang.runner.fake import FakeRunner


def plan_of(engine):
    g = engine.create_goal("Ship it", auto_plan=False)
    return engine.create_plan(g.id, "Main plan", with_planner=False)


def steps(engine, op_id):
    return [e for e in engine.store.merge_op_events(op_id) if e["type"] == "merge_step"]


def test_landed_task_has_every_state_with_its_shas(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f")
    start = git(repo, "rev-parse", "main")

    run(engine.wait_idle())

    assert engine.store.task(t.id).status == Status.DONE
    (op,) = engine.store.merge_ops(t.id)
    assert op["id"].startswith("M") and op["kind"] == "merge" and op["land_mode"] == "merge"
    assert op["state"] == "COMPLETED" and op["finished_at"] and op["error_class"] == ""
    landed = op["landed_sha"]
    assert op["base_sha"] == op["onto_sha"] == op["expected_old"] == start
    assert op["branch_sha_before"] and op["branch_sha"] and op["rebased_sha"] == op["validated_sha"] == landed
    assert engine.git.is_ancestor(landed, "main") and op["checkout_synced"] == 1
    assert op["rollback_tag"] == f"workgang/pre-{t.id}" and git(repo, "rev-parse", op["rollback_tag"]) == start
    assert op["finish_sha"] == git(repo, "rev-parse", "main") and op["gate_digest"]

    evs = steps(engine, op["id"])
    order = [e["new_state"] for e in evs if e["new_state"]]
    assert order == ["QUEUED", "PREPARING", "REBASING", "VALIDATING", "ROLLBACK_POINT_CREATED", "LANDING",
                     "LANDED", "COMPLETED"]
    by_step: dict = {}
    for e in evs:
        by_step.setdefault((e["data"]["step"], e["data"]["phase"]), e)
    # intent before each mutation, observed after, with the SHAs
    assert by_step[("QUEUED", "intent")]["data"]["base_sha"] == start
    assert by_step[("REBASING", "intent")]["data"]["onto_sha"] == start
    assert by_step[("REBASING", "observed")]["data"]["rebased_sha"] == landed
    assert by_step[("VALIDATING", "intent")]["data"]["expected_old"] == start
    assert by_step[("VALIDATING", "observed")]["data"]["validated_sha"] == landed
    assert by_step[("ROLLBACK_POINT_CREATED", "observed")]["data"]["tag_sha"] == start
    assert by_step[("LANDED", "observed")]["data"]["landed_sha"] == landed
    assert by_step[("LANDED", "observed")]["commit_sha"] == landed
    assert all(e["op_id"] == op["id"] and e["reason"] and e["task_id"] == t.id for e in evs)
    # the task's own events that belong to the op carry its id as correlation id
    merged = next(e for e in engine.store.events(t.id) if e["type"] == "merged")
    assert merged["op_id"] == op["id"]
    for a, b in zip([e for e in evs if e["new_state"]], [e for e in evs if e["new_state"]][1:]):
        assert b["prev_state"] == a["new_state"] and S(b["new_state"]) in merge.OP_TRANSITIONS[S(a["new_state"])]


def test_main_moved_is_recorded_on_the_op(engine, repo, tmp_path):
    from test_engine import _MOVE_MAIN, _gate_script
    _gate_script(engine, repo, tmp_path, "if runs == 0:\n" + "".join("    " + x + "\n" for x in _MOVE_MAIN.splitlines()))
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f")
    run(engine.wait_idle())
    (op,) = engine.store.merge_ops(t.id)
    assert op["state"] == "COMPLETED" and op["main_moves"] == 1 and op["expected_old"] != op["base_sha"]
    order = [e["new_state"] for e in steps(engine, op["id"]) if e["new_state"]]
    assert order[order.index("MAIN_MOVED") + 1] == "REBASING"
    moved = next(e for e in engine.store.events(t.id) if e["type"] == "merge_op")
    assert moved["op_id"] == op["id"]


def test_retryable_failure_retries_without_a_fix_attempt(engine, repo, monkeypatch):
    monkeypatch.setattr(merge, "RETRY_DELAYS", (0.0, 0.0, 0.0))
    real = engine.git.rebase_onto_main
    calls = []

    def flaky(task_id, onto=None):
        calls.append(onto)
        if len(calls) == 1:
            raise GitError("fatal: Unable to create '/x/.git/index.lock': File exists.")
        return real(task_id, onto)

    monkeypatch.setattr(engine.git, "rebase_onto_main", flaky)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f")
    run(engine.wait_idle())

    task = engine.store.task(t.id)
    assert task.status == Status.DONE and task.fix_attempts == 0
    first, second = engine.store.merge_ops(t.id)
    assert (first["state"], first["error_class"], first["attempt"]) == ("FAILED_RETRYABLE", "FAILED_RETRYABLE", 0)
    assert "index.lock" in first["error"]
    assert (second["state"], second["attempt"]) == ("COMPLETED", 1) and second["retry_at"] > 0
    assert (repo / "src" / "f.txt").exists()


def test_retryable_failures_give_up_after_three_retries(engine, repo, monkeypatch):
    monkeypatch.setattr(merge, "RETRY_DELAYS", (0.0, 0.0, 0.0))

    def down(task_id, onto=None):
        raise GitError("fatal: unable to access: Could not resolve host: example.com")

    monkeypatch.setattr(engine.git, "rebase_onto_main", down)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f")
    run(engine.wait_idle())

    task = engine.store.task(t.id)
    assert task.status == Status.ERROR and task.fix_attempts == 0
    ops = engine.store.merge_ops(t.id)
    assert [o["state"] for o in ops] == ["FAILED_RETRYABLE"] * 4 and [o["attempt"] for o in ops] == [0, 1, 2, 3]
    assert any(i.task_id == t.id and i.payload.get("kind") == "merge_retries" for i in engine.store.inbox())
    err = [e for e in engine.store.events(t.id) if e["type"] == "status"][-1]
    assert err["new_state"] == "error" and err["actor"] == "git"


def test_unexpected_error_is_fatal_and_goes_to_error(engine, repo, monkeypatch):
    def boom(task_id, onto=None):
        raise GitError("fatal: bad object deadbeef")

    monkeypatch.setattr(engine.git, "rebase_onto_main", boom)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.ERROR
    (op,) = engine.store.merge_ops(t.id)
    assert op["state"] == "FAILED_FATAL" and "bad object" in op["error"]


def test_gate_failure_closes_the_op_with_the_task_status(engine, repo):
    cfg = repo / ".workgang/config.toml"
    cfg.write_text(cfg.read_text().replace("sys.exit(0)", "sys.exit(1)"))
    from workgang.config import Config
    engine.config = Config.load(repo)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Breaks", "build")
    run(engine.wait_idle())
    ops = engine.store.merge_ops(t.id)
    assert [o["state"] for o in ops] == ["FAILED_CHECKS"] * 3 and engine.store.task(t.id).fix_attempts == 2
    # the terminal step and the status change are correlated by the op id
    status = [e for e in engine.store.merge_op_events(ops[0]["id"]) if e["type"] == "status"]
    assert status == [] or status[0]["op_id"] == ops[0]["id"]


def test_one_open_op_per_task(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "A", "build")
    engine.store.insert_merge_op(t.id, "merge", "QUEUED", actor="system", reason="test")
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        engine.store.insert_merge_op(t.id, "merge", "QUEUED", actor="system", reason="test")
    # a new merge supersedes a stale open op (left by a restart until T7 reconciles)
    op = engine.merger.create(t.id, "merge", actor="system", reason="test")
    states = [o["state"] for o in engine.store.merge_ops(t.id)]
    assert states == ["ABORTED", "QUEUED"] and engine.store.open_merge_op(t.id)["id"] == op["id"]


def test_cancel_while_queued_aborts_at_once(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "A", "build")
    engine.refresh()
    engine.store.set_status(t.id, Status.RUNNING, actor="scheduler", reason="test")
    engine.store.set_status(t.id, Status.MERGING, actor="agent", reason="test")
    engine.git.create_worktree(t.id)
    op = engine.merger.create(t.id, "merge", actor="agent", reason="test")
    run(engine.task_action(t.id, "cancel"))
    assert engine.store.task(t.id).status == Status.CANCELLED
    assert engine.store.merge_op(op["id"])["state"] == "ABORTED"
    assert not engine.git.worktree_exists(t.id)


def test_db_has_merge_ops(engine):
    from workgang.store import DB_VERSION
    assert DB_VERSION >= 4
    cols = {r[1] for r in engine.store.db.execute("PRAGMA table_info(merge_ops)")}
    assert {"expected_old", "validated_sha", "landed_sha", "cancel_requested", "retry_at"} <= cols


def test_transient_classifier():
    assert merge.is_transient("fatal: Unable to create '/r/.git/index.lock': File exists.")
    assert merge.is_transient("ssh: Could not resolve host: github.com")
    assert merge.is_transient(TimeoutError())
    assert not merge.is_transient("CONFLICT (content): Merge conflict in a.txt")


def test_pull_request_ops(engine, repo, tmp_path):
    from test_engine import FakeGitHub
    from workgang.github import PrStatus
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-u", "origin", "main")
    engine.config.data["git"]["land"] = "pr"
    engine.github = gh = FakeGitHub()
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat")

    async def go():
        await engine.wait_idle()
        (op,) = engine.store.merge_ops(t.id)
        assert (op["kind"], op["state"], op["pr_number"]) == ("pr", "AWAITING_PR", 7) and not op["finished_at"]
        assert op["validated_sha"] == git(origin, "rev-parse", f"workgang/{t.id}")
        git(repo, "push", "origin", f"workgang/{t.id}:main")
        merged = git(origin, "rev-parse", "main")
        gh.statuses.append(PrStatus(state="MERGED", head_sha="x", merge_commit=merged))
        await engine.poll_prs(force=True)
        return merged

    merged = run(go())
    assert engine.store.task(t.id).status == Status.DONE
    (op,) = engine.store.merge_ops(t.id)
    assert op["state"] == "COMPLETED" and op["pr_merge_sha"] == merged and op["landed_sha"] == merged
    order = [e["new_state"] for e in steps(engine, op["id"]) if e["new_state"]]
    assert order == ["QUEUED", "PREPARING", "REBASING", "VALIDATING", "PUSHING", "PR_OPENING", "AWAITING_PR",
                     "SYNCING_MAIN", "LANDED", "COMPLETED"]


# ==== reconciliation on restart (T7, design section 5) =========================================================
FEATURE = "fake: write src/f.txt feature\nfake: commit add f"


class Crash(BaseException):
    """The process ends here (a BaseException, so no ``except Exception`` in the engine survives it)."""


@contextlib.contextmanager
def crash_at(point=None, before=None, nth=1):
    """Arm a crash at the merge fault point ``point``, or just before an op enters state ``before`` (its ``nth``
    time), so the op is left exactly where a dying process would leave it."""
    hits = []
    real_fault, real_step = merge._fault, merge.MergeOps.step

    def fault(name):
        if name == point:
            hits.append(name)
            if len(hits) == nth:
                raise Crash(name)

    def step(self, op, state, **kw):
        if before is not None and state == before and self.store.merge_op(op["id"])["state"] != str(state):
            hits.append(str(state))
            if len(hits) == nth:
                raise Crash(str(state))
        return real_step(self, op, state, **kw)

    merge._fault, merge.MergeOps.step = fault, step
    try:
        yield hits
    finally:
        merge._fault, merge.MergeOps.step = real_fault, real_step
    assert len(hits) >= nth, f"never reached {point or before}"


def run_until_crash(engine, **kw):
    with crash_at(**kw):
        run(engine.wait_idle())


def restart(engine):
    """A new process: a new Engine on the same repository and database, with the old one's configuration."""
    e2 = Engine(engine.repo, runner=FakeRunner())
    e2.config.data = copy.deepcopy(engine.config.data)
    e2.github = engine.github
    return e2


def recover_and_run(engine):
    e2 = restart(engine)
    e2.recover()
    run(e2.wait_idle())
    return e2


def reconcile_codes(engine, task_id):
    return [e["data"]["code"] for e in engine.store.events(task_id) if e["type"] == "reconcile"]


def assert_landed_once(e2, repo, t, ops=1):
    """Final state after a crash and a restart: done, one landing, nothing lost, nothing duplicated."""
    task = e2.store.task(t.id)
    assert task.status == Status.DONE and task.fix_attempts == 0
    states = [o["state"] for o in e2.store.merge_ops(t.id)]
    assert states == ["COMPLETED"] * ops
    op = e2.store.merge_ops(t.id)[-1]
    assert op["landed_sha"] and e2.git.is_ancestor(op["landed_sha"], "main")
    assert (repo / "src" / "f.txt").read_text().strip() == "feature"
    subjects = git(repo, "log", "--format=%s", "main").splitlines()
    assert subjects.count("add f") == 1                                      # no duplicate commit
    assert sum(1 for s in subjects if s.startswith(f"workgang: {t.id} done")) == 1
    assert [c["subject"] for c in e2.store.commits(task_id=t.id)].count("add f") == 1
    assert sum(1 for e in e2.store.events(t.id) if e["type"] == "merged") == 1
    assert not e2.git.worktree_exists(t.id)
    assert git(repo, "status", "--porcelain") == ""
    order = [e["new_state"] for e in steps(e2, op["id"]) if e["new_state"]]
    for a, b in itertools.pairwise(order):
        assert b == a or S(b) in merge.OP_TRANSITIONS[S(a)]
    return op


def gate_counter(engine, repo, tmp_path):
    from test_engine import _gate_script
    return _gate_script(engine, repo, tmp_path, "")


def test_crash_while_queued_resumes_at_preparing(engine, repo):
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    run_until_crash(engine, before=S.PREPARING)
    (op,) = engine.store.merge_ops(t.id)
    assert op["state"] == "QUEUED" and engine.store.task(t.id).status == Status.MERGING

    e2 = recover_and_run(engine)
    assert_landed_once(e2, repo, t)
    assert reconcile_codes(e2, t.id) == ["resume"]


def test_crash_while_preparing_resumes_preparing(engine, repo):
    t = engine.create_task(plan_of(engine).id, "Feature", "build",
                           "fake: write src/f.txt feature\nfake: commit add f\nfake: write src/g.txt loose")
    run_until_crash(engine, point="prepare.after_commit")
    assert engine.store.open_merge_op(t.id)["state"] == "PREPARING"

    e2 = recover_and_run(engine)
    assert_landed_once(e2, repo, t)
    assert (repo / "src" / "g.txt").exists()      # the uncommitted work, committed by the first PREPARING, landed


def test_crash_mid_rebase_aborts_the_rebase_and_rebases_again(engine, repo):
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    run_until_crash(engine, point="rebase.before")
    op = engine.store.open_merge_op(t.id)
    assert op["state"] == "REBASING"
    # The process died with git half-way through a rebase onto a newer main.
    (repo / "outside.txt").write_text("x")
    git(repo, "add", "outside.txt")
    git(repo, "commit", "-m", "outside commit")
    wt = engine.git.worktree_path(t.id)
    subprocess.run(["git", "rebase", "--exec", "exit 1", "main"], cwd=wt, capture_output=True, check=False)
    assert merge._rebase_in_progress(engine.git, wt)

    e2 = recover_and_run(engine)
    op = assert_landed_once(e2, repo, t)
    assert reconcile_codes(e2, t.id)[:2] == ["rebase_aborted", "retry_rebase"]
    assert op["onto_sha"] == op["expected_old"] == git(repo, "rev-parse", "main~2")   # the outside commit
    assert (repo / "outside.txt").exists() and git(repo, "log", "--format=%s", "main").count("outside commit") == 1


def test_crash_after_a_finished_rebase_validates_it(engine, repo, tmp_path):
    marks = gate_counter(engine, repo, tmp_path)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    run_until_crash(engine, point="rebase.after")
    op = engine.store.open_merge_op(t.id)
    assert op["state"] == "REBASING" and not op["rebased_sha"]

    e2 = recover_and_run(engine)
    op = assert_landed_once(e2, repo, t)
    assert reconcile_codes(e2, t.id)[0] == "rebase_finished" and marks.read_text() == "1"
    order = [e["new_state"] for e in steps(e2, op["id"]) if e["new_state"]]
    assert order.count("REBASING") == 1         # not rebased again


def test_crash_during_validation_runs_the_gate_again(engine, repo, tmp_path):
    marks = gate_counter(engine, repo, tmp_path)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    run_until_crash(engine, point="gate.after")      # passed, verdict not recorded
    op = engine.store.open_merge_op(t.id)
    assert op["state"] == "VALIDATING" and not op["validated_sha"] and marks.read_text() == "1"

    e2 = recover_and_run(engine)
    assert_landed_once(e2, repo, t)
    assert reconcile_codes(e2, t.id) == ["revalidate"] and marks.read_text() == "2"


def test_crash_during_validation_with_main_moved_rebases_again(engine, repo, tmp_path):
    marks = gate_counter(engine, repo, tmp_path)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    run_until_crash(engine, point="gate.before")
    (repo / "outside.txt").write_text("x")
    git(repo, "add", "outside.txt")
    git(repo, "commit", "-m", "outside commit")
    outside = git(repo, "rev-parse", "main")

    e2 = recover_and_run(engine)
    op = assert_landed_once(e2, repo, t)
    assert reconcile_codes(e2, t.id) == ["main_moved"] and op["main_moves"] == 1
    assert op["expected_old"] == outside and marks.read_text() == "1"   # validated once, on the new main


def test_crash_after_the_rollback_tag_lands_without_revalidating(engine, repo, tmp_path):
    marks = gate_counter(engine, repo, tmp_path)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    start = git(repo, "rev-parse", "main")
    run_until_crash(engine, point="tag.after")
    op = engine.store.open_merge_op(t.id)
    assert op["state"] == "ROLLBACK_POINT_CREATED" and git(repo, "rev-parse", f"workgang/pre-{t.id}") == start

    e2 = recover_and_run(engine)
    op = assert_landed_once(e2, repo, t)
    assert reconcile_codes(e2, t.id) == ["land"] and marks.read_text() == "1"       # decision T2/2
    assert op["landed_sha"] == op["validated_sha"] and git(repo, "rev-parse", f"workgang/pre-{t.id}") == start


def test_crash_after_the_rollback_tag_with_main_moved_drops_the_tag(engine, repo, tmp_path):
    marks = gate_counter(engine, repo, tmp_path)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    run_until_crash(engine, point="land.before_cas")
    old = engine.store.open_merge_op(t.id)
    assert old["state"] == "LANDING"
    (repo / "outside.txt").write_text("x")
    git(repo, "add", "outside.txt")
    git(repo, "commit", "-m", "outside commit")
    outside = git(repo, "rev-parse", "main")

    e2 = restart(engine)
    e2.recover()
    assert e2.store.open_merge_op(t.id)["state"] == "MAIN_MOVED"
    assert subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/tags/workgang/pre-{t.id}"], cwd=repo,
                          capture_output=True, check=False).returncode != 0          # no landing, no rollback point
    run(e2.wait_idle())
    op = assert_landed_once(e2, repo, t)
    assert reconcile_codes(e2, t.id) == ["main_moved"] and marks.read_text() == "2"
    assert op["expected_old"] == outside and not e2.git.is_ancestor(old["validated_sha"], "main")
    assert git(repo, "rev-parse", f"workgang/pre-{t.id}") == outside


def test_crash_before_the_compare_and_swap_retries_it(engine, repo, tmp_path):
    marks = gate_counter(engine, repo, tmp_path)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    run_until_crash(engine, point="land.before_cas")
    validated = engine.store.open_merge_op(t.id)["validated_sha"]

    e2 = recover_and_run(engine)
    op = assert_landed_once(e2, repo, t)
    assert reconcile_codes(e2, t.id) == ["land"] and marks.read_text() == "1" and op["landed_sha"] == validated


def test_crash_after_the_compare_and_swap_records_the_landing(engine, repo, tmp_path):
    """The key case: main moved, nothing recorded, and the primary checkout not yet brought forward."""
    marks = gate_counter(engine, repo, tmp_path)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    start = git(repo, "rev-parse", "main")
    run_until_crash(engine, point="land.after_cas")
    op = engine.store.open_merge_op(t.id)
    assert op["state"] == "LANDING" and not op["landed_sha"]
    validated = op["validated_sha"]
    assert git(repo, "rev-parse", "main") == validated
    git(repo, "read-tree", "-m", "-u", validated, start)     # as if it died before the checkout sync
    assert git(repo, "status", "--porcelain") != ""

    e2 = recover_and_run(engine)
    op = assert_landed_once(e2, repo, t)
    assert reconcile_codes(e2, t.id) == ["landed"] and marks.read_text() == "1"
    assert op["landed_sha"] == validated and op["checkout_synced"] == 1
    assert git(repo, "rev-parse", "main~1") == validated      # the spec commit on top, nothing else


def test_crash_after_landing_finishes_once(engine, repo):
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    run_until_crash(engine, point="finish.after_ledger")
    op = engine.store.open_merge_op(t.id)
    assert op["state"] == "LANDED" and engine.store.task(t.id).status == Status.MERGING
    assert not any(e["type"] == "merged" for e in engine.store.events(t.id))

    e2 = restart(engine)
    e2.recover()
    e2.recover()     # reconciling twice changes nothing more
    run(e2.wait_idle())
    op = assert_landed_once(e2, repo, t)
    assert reconcile_codes(e2, t.id) == ["finish", "finish"]
    done = [e for e in e2.store.events(t.id) if e["type"] == "status" and e["new_state"] == "done"]
    assert len(done) == 1 and op["finish_sha"] == git(repo, "rev-parse", "main")


def test_crash_after_status_done_finishes_the_rest(engine, repo, monkeypatch):
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    real = engine._main_commit_async

    async def die(*a, **kw):
        raise Crash("before the spec commit")

    monkeypatch.setattr(engine, "_main_commit_async", die)
    run(engine.wait_idle())
    monkeypatch.setattr(engine, "_main_commit_async", real)
    assert engine.store.task(t.id).status == Status.DONE and engine.store.open_merge_op(t.id)["state"] == "LANDED"

    e2 = recover_and_run(engine)
    assert_landed_once(e2, repo, t)


def test_crash_while_main_moved_rebases_again(engine, repo, tmp_path):
    from test_engine import _MOVE_MAIN, _gate_script
    _gate_script(engine, repo, tmp_path, "if runs == 0:\n" + "".join("    " + x + "\n" for x in _MOVE_MAIN.splitlines()))
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    run_until_crash(engine, before=S.REBASING, nth=2)
    assert engine.store.open_merge_op(t.id)["state"] == "MAIN_MOVED"

    e2 = recover_and_run(engine)
    op = assert_landed_once(e2, repo, t)
    assert reconcile_codes(e2, t.id) == ["resume"] and op["main_moves"] == 1
    assert (tmp_path / "gate_runs").read_text() == "2"


def test_open_op_for_a_task_that_moved_on_is_closed(engine, repo):
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    run_until_crash(engine, point="rebase.before")
    engine.store.update_task(t.id, status=Status.READY)       # a bug or a hand edit: status and op disagree
    e2 = restart(engine)
    e2.recover()
    assert e2.store.merge_ops(t.id)[0]["state"] == "ABORTED" and reconcile_codes(e2, t.id) == ["status_mismatch"]


# ---- pull request mode --------------------------------------------------------------------------------------
def _pr_setup(engine, repo, tmp_path):
    from test_engine import FakeGitHub
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-u", "origin", "main")
    engine.config.data["git"]["land"] = "pr"
    engine.github = FakeGitHub()
    return origin


def _assert_pr_open(e2, origin, t):
    task = e2.store.task(t.id)
    assert task.status == Status.PR_OPEN and task.pr_number == 7
    (op,) = e2.store.merge_ops(t.id)
    assert op["state"] == "AWAITING_PR" and op["pr_number"] == 7 and not op["finished_at"]
    assert git(origin, "rev-parse", f"workgang/{t.id}") == op["validated_sha"]
    assert e2.git.worktree_exists(t.id)
    return op


def test_crash_after_the_push_opens_the_pull_request(engine, repo, tmp_path):
    origin = _pr_setup(engine, repo, tmp_path)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat")
    run_until_crash(engine, point="push.after")
    assert engine.store.open_merge_op(t.id)["state"] == "PUSHING"
    git(repo, "config", "--unset", f"branch.workgang/{t.id}.workgang-pushed")   # died before recording it

    e2 = recover_and_run(engine)
    _assert_pr_open(e2, origin, t)
    assert reconcile_codes(e2, t.id) == ["pushed"] and len(e2.github.created) == 1
    assert git(repo, "config", "--get", f"branch.workgang/{t.id}.workgang-pushed") == git(origin, "rev-parse",
                                                                                         f"workgang/{t.id}")


def test_crash_before_the_push_pushes_again(engine, repo, tmp_path):
    origin = _pr_setup(engine, repo, tmp_path)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat")
    run_until_crash(engine, before=S.PUSHING)
    engine.store.update_merge_op(engine.store.open_merge_op(t.id)["id"], state="PUSHING", actor="system",
                                 phase="intent", reason="test: died after recording the intent")

    e2 = recover_and_run(engine)
    _assert_pr_open(e2, origin, t)
    assert reconcile_codes(e2, t.id) == ["retry_push"]


def test_crash_after_creating_the_pull_request_records_it(engine, repo, tmp_path):
    origin = _pr_setup(engine, repo, tmp_path)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat")
    run_until_crash(engine, point="pr.after_create")
    assert engine.store.open_merge_op(t.id)["state"] == "PR_OPENING"
    assert engine.store.task(t.id).status == Status.MERGING

    e2 = recover_and_run(engine)
    _assert_pr_open(e2, origin, t)
    assert reconcile_codes(e2, t.id) == ["resume"]


def test_awaiting_pr_is_left_to_polling(engine, repo, tmp_path):
    from workgang.github import PrStatus
    origin = _pr_setup(engine, repo, tmp_path)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat")
    run(engine.wait_idle())

    e2 = recover_and_run(engine)
    op = _assert_pr_open(e2, origin, t)
    assert reconcile_codes(e2, t.id) == ["awaiting_pr"]
    git(repo, "push", "origin", f"workgang/{t.id}:main")
    merged = git(origin, "rev-parse", "main")
    e2.github.statuses.append(PrStatus(state="MERGED", head_sha="x", merge_commit=merged))
    run(e2.poll_prs(force=True))
    assert e2.store.task(t.id).status == Status.DONE and e2.store.merge_op(op["id"])["state"] == "COMPLETED"


def _merge_pr_and_crash(engine, repo, origin, t, monkeypatch, *, after_sync):
    from workgang.github import PrStatus
    run(engine.wait_idle())
    git(repo, "push", "origin", f"workgang/{t.id}:main")
    merged = git(origin, "rev-parse", "main")
    engine.github.statuses.append(PrStatus(state="MERGED", head_sha="x", merge_commit=merged))
    real = engine.git.sync_main

    def sync(remote):
        if after_sync:
            real(remote)
        raise Crash("sync")

    monkeypatch.setattr(engine.git, "sync_main", sync)
    with pytest.raises(Crash):
        run(engine.poll_prs(force=True))
    monkeypatch.setattr(engine.git, "sync_main", real)
    assert engine.store.open_merge_op(t.id)["state"] == "SYNCING_MAIN"
    return merged


@pytest.mark.parametrize("after_sync", [False, True])
def test_crash_while_syncing_main_after_the_pr_merged(engine, repo, tmp_path, monkeypatch, after_sync):
    origin = _pr_setup(engine, repo, tmp_path)
    t = engine.create_task(plan_of(engine).id, "Feature", "build", "fake: write feat.txt v1\nfake: commit feat")
    merged = _merge_pr_and_crash(engine, repo, origin, t, monkeypatch, after_sync=after_sync)

    e2 = recover_and_run(engine)
    task = e2.store.task(t.id)
    assert task.status == Status.DONE
    (op,) = e2.store.merge_ops(t.id)
    assert op["state"] == "COMPLETED" and op["pr_merge_sha"] == merged and e2.git.is_ancestor(merged, "main")
    assert reconcile_codes(e2, t.id) == (["landed"] if after_sync else ["retry_sync"])
    assert git(repo, "log", "--format=%s", "main").splitlines().count("feat") == 1
    assert sum(1 for e in e2.store.events(t.id) if e["type"] == "merged") == 1
    assert not e2.git.worktree_exists(t.id)
