"""Crash tests at every fault point (T8; design .workgang/reviews/T2.md, sections 5 and 9).

Each case arms one point in :mod:`workgang.faults`, runs until the simulated crash, then restarts: a new ``Engine``
on the same repository and database whose reconciliation itself crashes after its first step, then a third
``Engine`` that reconciles twice and runs to the end. The end state must be the one an uninterrupted run reaches:
no lost or duplicated work, main at a validated commit, rollback tags consistent, every op closed, the worktree and
branch disposed of, no inbox items left, and only legal task and op transitions in the event history.

The crash is an in-process ``BaseException`` (or ``Popen.kill()`` of the step's subprocess), so the tests run the
same on Windows."""
import itertools
import subprocess
import sys
from dataclasses import dataclass, field

import pytest
from conftest import git, run
from test_merge_ops import plan_of, restart

from workgang import faults, merge
from workgang.faults import SimulatedCrash
from workgang.github import PrStatus
from workgang.merge import OpState as S
from workgang.models import TRANSITIONS, Mode, Status

FEATURE = "fake: write src/f.txt feature\nfake: commit add f\nfake: write src/g.txt loose"


@pytest.fixture(autouse=True)
def _disarm():
    faults.disarm()
    yield
    faults.disarm()


class FakeGitHub:
    """Like ``gh``: creating a pull request for a branch that already has one finds that one."""

    def __init__(self):
        self.prs: dict[str, int] = {}
        self.statuses: list[PrStatus] = []

    def create_pr(self, branch, base, title, body, draft=False):
        number = self.prs.setdefault(branch, 7 + len(self.prs))
        return number, f"https://github.com/o/r/pull/{number}"

    def status(self, number):
        return self.statuses.pop(0)

    def failed_log(self, url, max_chars=6000):
        return ""


# ==== scenarios: how to get to a point, and how to drive the restarted engine to the end ========================
@dataclass
class Ctx:
    engine: object
    repo: object
    tmp: object
    tasks: list = field(default_factory=list)
    origin: object = None
    base: str = ""          # rollback: main before the rolled-back task
    old: str = ""           # rollback: main before the rollback


def _gate(c: Ctx):
    """A gate that counts its runs (the ``*.during`` kill starts it too, so only "ran at least once" is asserted)."""
    mark = c.tmp / "gate_runs"
    script = c.tmp / "gate.py"
    script.write_text(f"import pathlib\np = pathlib.Path({str(mark)!r})\n"
                      "p.write_text(str(int(p.read_text()) + 1 if p.exists() else 1))\n", newline="\n")
    c.engine.config.data["gate"]["commands"] = [f'"{sys.executable}" "{script}"']


def setup_merge(c: Ctx, checks=False):
    _gate(c)
    extra = {"acceptance": [{"id": "tests", "command": f'"{sys.executable}" -c "print(1)"'}]} if checks else {}
    c.tasks = [c.engine.create_task(plan_of(c.engine).id, "Feature", "build", FEATURE, **extra)]


def setup_pr(c: Ctx):
    c.origin = c.tmp / "origin.git"
    git(c.tmp, "init", "--bare", "-b", "main", str(c.origin))
    git(c.repo, "remote", "add", "origin", str(c.origin))
    git(c.repo, "push", "-u", "origin", "main")
    c.engine.config.data["git"]["land"] = "pr"
    c.engine.github = FakeGitHub()
    setup_merge(c)


def merge_pr(c: Ctx, e):
    """Someone merges the open pull request on the remote; Workgang's next poll notices."""
    t = c.tasks[0]
    assert e.store.task(t.id).status == Status.PR_OPEN
    git(c.repo, "push", "origin", f"workgang/{t.id}:main")
    e.github.statuses.append(PrStatus(state="MERGED", head_sha="x", merge_commit=git(c.origin, "rev-parse", "main")))
    return e.poll_prs(force=True)


def drive_merge(c: Ctx):
    run(c.engine.wait_idle())          # a crash inside a merge task ends that task; wait_idle then returns


def drive_prsync(c: Ctx):
    run(c.engine.wait_idle())
    with pytest.raises(SimulatedCrash):
        run(merge_pr(c, c.engine))


def setup_rollback(c: Ctx):
    setup_merge(c)
    run(c.engine.wait_idle())
    assert c.engine.store.task(c.tasks[0].id).status == Status.DONE
    c.engine.set_mode(Mode.PAUSED)     # the reopened task stays ready instead of running again
    c.base = git(c.repo, "rev-parse", f"workgang/pre-{c.tasks[0].id}")
    c.old = git(c.repo, "rev-parse", "main")


def drive_rollback(c: Ctx):
    with pytest.raises(SimulatedCrash):
        run(c.engine.rollback(c.tasks[0].id))


def setup_two(c: Ctx):
    _gate(c)
    p = plan_of(c.engine)
    c.tasks = [c.engine.create_task(p.id, "Feature", "build", FEATURE),
               c.engine.create_task(p.id, "Other", "build", "fake: write src/o.txt other\nfake: commit add o")]


def finish_pr(c: Ctx, e):
    if e.store.task(c.tasks[0].id).status == Status.PR_OPEN:
        run(merge_pr(c, e))
        run(e.wait_idle())


SCENARIOS = {
    #            setup            drive           after the restarted engine is idle
    "merge":    (setup_merge,    drive_merge,    None),
    "checks":   (lambda c: setup_merge(c, checks=True), drive_merge, None),
    "pr":       (setup_pr,       drive_merge,    finish_pr),
    "prsync":   (setup_pr,       drive_prsync,   finish_pr),
    "rollback": (setup_rollback, drive_rollback, None),
    "two":      (setup_two,      drive_merge,    None),
}


# ==== the end state ===============================================================================================
def tag(repo, task_id):
    return subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/tags/workgang/pre-{task_id}"], cwd=repo,
                          capture_output=True, text=True, check=False).stdout.strip()


def branch_exists(repo, task_id):
    return subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/workgang/{task_id}"], cwd=repo,
                          capture_output=True, check=False).returncode == 0


def assert_events_legal(e):
    """Every task status change is in ``models.TRANSITIONS``; every op's states follow ``OP_TRANSITIONS``; every
    event that names an op names one that exists."""
    ops = {o["id"]: o for o in e.store.merge_ops()}
    for t in e.store.tasks():
        for ev in e.store.events(t.id):
            if ev["op_id"]:
                assert ev["op_id"] in ops, ev
            if ev["type"] == "status" and ev["prev_state"] and ev["prev_state"] != ev["new_state"]:
                assert Status(ev["new_state"]) in TRANSITIONS[Status(ev["prev_state"])], ev
    for op in ops.values():
        order = [ev["new_state"] for ev in e.store.merge_op_events(op["id"])
                 if ev["type"] == "merge_step" and ev["new_state"]]
        assert order[0] == "QUEUED", order
        for a, b in itertools.pairwise(order):
            assert b == a or S(b) in merge.OP_TRANSITIONS[S(a)], (op["id"], order)


def assert_landed(e, c: Ctx, t, filename, content, subject):
    """``t`` landed exactly once, at a validated commit, and was finished exactly once."""
    repo = c.repo
    task = e.store.task(t.id)
    assert task.status == Status.DONE and task.fix_attempts == 0
    ops = [o for o in e.store.merge_ops(t.id) if o["kind"] != "rollback"]
    assert all(o["finished_at"] for o in ops) and ops[-1]["state"] == "COMPLETED"
    assert all(o["state"] == "ABORTED" for o in ops[:-1])            # superseded only, never a second landing
    op = ops[-1]
    landed = op["landed_sha"]
    assert landed and e.git.is_ancestor(landed, "main")
    assert (repo / filename).read_text().strip() == content
    log = git(repo, "log", "--format=%s", "main").splitlines()
    assert log.count(subject) == 1                                    # no lost or duplicated commit
    assert sum(1 for s in log if s.startswith(f"workgang: {t.id} done")) == 1
    assert [x["subject"] for x in e.store.commits(task_id=t.id)].count(subject) == 1    # ledger: once
    evs = e.store.events(t.id)
    assert sum(1 for x in evs if x["type"] == "merged") == 1
    assert sum(1 for x in evs if x["type"] == "status" and x["new_state"] == "done") == 1
    assert not e.git.worktree_exists(t.id) and not branch_exists(repo, t.id)
    if op["kind"] == "merge":
        # main is at a validated commit: what landed is what the gate passed, with only Workgang's own record
        # commits on top (and, in the two-task case, the other task's landing)
        assert landed == op["validated_sha"] == op["rebased_sha"]
        verdicts = [x["data"] for x in e.store.merge_op_events(op["id"]) if x["type"] == "merge_step"
                    and x["data"].get("phase") == "observed" and x["data"].get("validated_sha") == landed]
        assert verdicts and verdicts[-1]["verdict"] == "passed"
        assert tag(repo, t.id) == op["expected_old"] and e.git.is_ancestor(op["expected_old"], landed)
    else:
        assert landed == git(c.origin, "rev-parse", "main") or e.git.is_ancestor(git(c.origin, "rev-parse", "main"),
                                                                                landed)
        assert len(e.github.prs) == 1                                 # one pull request, never a second
    return op


def assert_end_state(e, c: Ctx, scenario):
    repo = c.repo
    assert git(repo, "status", "--porcelain") == ""                   # the checkout followed main
    assert not e.store.merge_ops(open_only=True)                      # every op closed
    assert [i for i in e.store.inbox() if i.open] == []               # nothing left for the user
    assert_events_legal(e)
    t = c.tasks[0]
    if scenario == "rollback":
        assert git(repo, "rev-parse", "main") == c.base and not (repo / "src" / "f.txt").exists()
        assert e.store.task(t.id).status == Status.READY and tag(repo, t.id) == ""
        (rb,) = [o for o in e.store.merge_ops(t.id) if o["kind"] == "rollback"]
        assert rb["state"] == "COMPLETED" and rb["landed_sha"] == c.base and rb["expected_old"] == c.old
        (ev,) = [x for x in e.store.events(t.id) if x["type"] == "rollback"]
        assert ev["data"]["from_sha"] == c.old and ev["data"]["to_sha"] == c.base
        assert all(x["kind"] == "rolled_back" for x in e.store.commits(task_id=t.id) if x["subject"] == "add f")
        return
    assert_landed(e, c, t, "src/f.txt", "feature", "add f")
    assert (repo / "src" / "g.txt").read_text().strip() == "loose"   # uncommitted work, committed once and landed
    if scenario == "checks":
        op = e.store.merge_ops(t.id)[-1]
        rows = [r for r in e.store.evidence(t.id) if r["sha"] == op["landed_sha"]]
        assert rows and all(r["status"] == "passed" for r in rows)
    if scenario == "two":
        assert_landed(e, c, c.tasks[1], "src/o.txt", "other", "add o")


# ==== the harness =================================================================================================
def crash_and_recover(engine, repo, tmp_path, scenario, point, *, reconcile_crashes=1, **arm):
    """Crash at ``point``, then restart: ``reconcile_crashes`` starts whose reconciliation crashes after its first
    step, then one that reconciles twice and runs to the end. Returns the last engine and the scenario context."""
    setup, drive, finish = SCENARIOS[scenario]
    c = Ctx(engine, repo, tmp_path)
    setup(c)
    faults.disarm()
    with faults.armed(point, **arm):
        drive(c)
    assert faults.fired == [point], f"{point} was never reached"
    assert engine.store.merge_ops(open_only=True), "the crash left no open merge operation"
    e = engine
    for _ in range(reconcile_crashes):
        e = restart(e)
        with faults.armed("reconcile.after_step"), pytest.raises(SimulatedCrash):
            e.recover()
    e = restart(e)
    e.recover()
    e.recover()          # reconciling again before anything resumed changes nothing more
    run(e.wait_idle())
    if finish:
        finish(c, e)
    return e, c


# (point, scenario, arm options). Every point in faults.POINTS has at least one case (see the test below).
CASES = [
    ("op.created", "merge", {}),
    ("prepare.before_commit", "merge", {}),
    ("prepare.after_commit", "merge", {}),
    ("prepare.after_fetch", "pr", {}),
    ("rebase.before", "merge", {}),
    ("rebase.during", "merge", {"kill": True}),
    ("rebase.after", "merge", {}),
    ("gate.before", "merge", {}),
    ("gate.during", "merge", {"kill": True}),
    ("checks.before", "checks", {}),
    ("gate.after", "merge", {}),
    ("tag.before", "merge", {}),
    ("tag.after", "merge", {}),
    ("land.before_cas", "merge", {}),
    ("land.after_cas", "merge", {}),
    ("land.after_checkout_sync", "merge", {}),
    ("land.after_record", "merge", {}),
    ("finish.after_ledger", "merge", {}),
    ("finish.after_status_done", "merge", {}),
    ("finish.after_spec_commit", "merge", {}),
    ("finish.during_worktree_removal", "merge", {"kill": True}),
    ("push.after", "pr", {}),
    ("pr.after_create", "pr", {}),
    ("prsync.after_fetch", "prsync", {}),
    ("prsync.after_cas", "prsync", {}),
    ("rollback.before_cas", "rollback", {}),
    ("rollback.after_cas", "rollback", {}),
    ("rollback.after_tags", "rollback", {}),
    # the "persist after" write fails after: the commit in PREPARING, the rebase, the tag, the compare-and-swap
    # (handled like a crash at 3, 7, 12 and 14), and the push in pull request mode
    ("db.write_fails", "merge", {"nth": 1}),
    ("db.write_fails", "merge", {"nth": 2}),
    ("db.write_fails", "merge", {"nth": 4}),
    ("db.write_fails", "merge", {"nth": 5}),
    ("db.write_fails", "pr", {"nth": 4}),
]


def _id(case):
    point, scenario, arm = case
    return f"{point}-{scenario}" + "".join(f"-{k}{v}" for k, v in arm.items() if k != "kill")


# The first reconciliation decision for each case (the reconcile event codes of design section 5): the path taken.
FIRST_CODE = {
    "rebase.before-merge": "rebase_finished",      # nothing moved: the branch already sits on main
    "rebase.during-merge": "rebase_aborted",
    "rebase.after-merge": "rebase_finished",
    "gate.before-merge": "revalidate", "gate.during-merge": "revalidate", "checks.before-checks": "revalidate",
    "gate.after-merge": "revalidate",
    "tag.before-merge": "land", "tag.after-merge": "land", "land.before_cas-merge": "land",   # decision T2/2
    "land.after_cas-merge": "landed", "land.after_checkout_sync-merge": "landed",
    "land.after_record-merge": "finish", "finish.after_ledger-merge": "finish",
    "finish.after_status_done-merge": "status_mismatch", "finish.after_spec_commit-merge": "status_mismatch",
    "finish.during_worktree_removal-merge": "status_mismatch",   # the task is done already; finish carries on
    "push.after-pr": "pushed", "pr.after_create-pr": "resume",
    "prsync.after_fetch-prsync": "retry_sync", "prsync.after_cas-prsync": "landed",
    "rollback.before_cas-rollback": "retry", "rollback.after_cas-rollback": "rolled_back",
    "rollback.after_tags-rollback": "finish",
    "db.write_fails-merge-nth2": "rebase_finished", "db.write_fails-merge-nth4": "land",
    "db.write_fails-merge-nth5": "landed", "db.write_fails-pr-nth4": "pushed",
}


@pytest.mark.parametrize("case", CASES, ids=[_id(c) for c in CASES])
def test_crash_at_fault_point_then_restart(engine, repo, tmp_path, case):
    point, scenario, arm = case
    e, c = crash_and_recover(engine, repo, tmp_path, scenario, point, **arm)
    assert_end_state(e, c, scenario)
    codes = [x["data"]["code"] for x in e.store.events(c.tasks[0].id) if x["type"] == "reconcile"]
    assert codes and codes[0] == FIRST_CODE.get(_id(case), "resume"), codes


@pytest.mark.parametrize("scenario", ["merge", "checks", "pr", "rollback", "two"])
def test_uncrashed_run_reaches_the_same_end_state(engine, repo, tmp_path, scenario):
    """The reference: the end state the crash tests assert is the one a run without a crash reaches."""
    setup, _drive, finish = SCENARIOS[scenario]
    c = Ctx(engine, repo, tmp_path)
    setup(c)
    if scenario == "rollback":
        run(engine.rollback(c.tasks[0].id))
    run(engine.wait_idle())
    if finish:
        finish(c, engine)
    assert_end_state(engine, c, scenario)


def test_crash_during_reconciliation_with_two_open_ops(engine, repo, tmp_path):
    """Point 28 with more than one open op: the first start dies after reconciling the first op, the second start
    after the first again, and the third finishes both. One task died holding its rollback tag, the other after its
    compare-and-swap, so the first must notice main moved and rebase again."""
    c = Ctx(engine, repo, tmp_path)
    setup_two(c)
    faults.arm("tag.after")
    faults.arm("land.after_cas")
    drive_merge(c)
    assert sorted(faults.fired) == ["land.after_cas", "tag.after"]
    assert len(engine.store.merge_ops(open_only=True)) == 2
    faults.disarm()
    e = engine
    for _ in range(2):
        e = restart(e)
        with faults.armed("reconcile.after_step"), pytest.raises(SimulatedCrash):
            e.recover()
    e = restart(e)
    e.recover()
    run(e.wait_idle())
    assert_end_state(e, c, "two")
    codes = [x["data"]["code"] for t in c.tasks for x in e.store.events(t.id) if x["type"] == "reconcile"]
    assert "landed" in codes and "main_moved" in codes


# ==== integration candidates (T19; .workgang/reviews/T18.md, section 9) =========================================
INT_FEATURE = "fake: write src/f.txt feature\nfake: commit add f"
INT_OTHER = "fake: write src/o.txt other\nfake: commit add o"


def setup_integration(c: Ctx):
    """Two tasks that share one integration candidate (batch of 2), with a passing integration check."""
    _gate(c)
    c.engine.config.data["gate"]["integration_commands"] = [f'"{sys.executable}" -c "print(3)"']
    c.engine.config.data["gate"]["integration_batch_max"] = 2
    p = plan_of(c.engine)
    c.tasks = [c.engine.create_task(p.id, "Feature", "build", INT_FEATURE),
               c.engine.create_task(p.id, "Other", "build", INT_OTHER)]


def drive_integration(c: Ctx):
    import asyncio
    import time

    async def go():
        e = c.engine
        async with e.integration_lock:   # both tasks queue up while a run is "in progress"
            end = time.monotonic() + 30
            while time.monotonic() < end:
                await e.tick()
                ops = [e.store.open_merge_op(t.id) for t in c.tasks]
                if all(o is not None and o["state"] == "AWAITING_INTEGRATION" for o in ops):
                    break
                await asyncio.sleep(0.05)
        await e.wait_idle()

    run(go())


def assert_integration_end_state(e, c: Ctx):
    from workgang.integration import INTEGRATION_ID
    repo = c.repo
    assert git(repo, "status", "--porcelain") == ""
    assert not e.store.merge_ops(open_only=True)
    assert [i for i in e.store.inbox() if i.open] == []
    assert_events_legal(e)
    ops = [o for o in e.store.merge_ops(INTEGRATION_ID) if o["kind"] == "integration"]
    assert ops[-1]["state"] == "COMPLETED" and all(o["state"] == "ABORTED" for o in ops[:-1])
    iop = ops[-1]
    assert iop["landed_sha"] == iop["candidate_sha"] and e.git.is_ancestor(iop["candidate_sha"], "main")
    assert not e.git.ref_exists(f"refs/heads/{iop['candidate_branch']}")
    rows = e.store.op_tasks(iop["id"])
    assert [r["status"] for r in rows] == ["landed", "landed"]
    assert tag(repo, rows[0]["task_id"]) == iop["expected_old"] and tag(repo, rows[1]["task_id"]) == rows[0]["tip_sha"]
    log = git(repo, "log", "--format=%s", "main").splitlines()
    for t, f, content, subject in ((c.tasks[0], "src/f.txt", "feature", "add f"),
                                   (c.tasks[1], "src/o.txt", "other", "add o")):
        task = e.store.task(t.id)
        assert task.status == Status.DONE and task.fix_attempts == 0
        assert (repo / f).read_text().strip() == content
        assert log.count(subject) == 1
        assert sum(1 for s in log if s.startswith(f"workgang: {t.id} done")) == 1
        assert [x["subject"] for x in e.store.commits(task_id=t.id)].count(subject) == 1
        evs = e.store.events(t.id)
        assert sum(1 for x in evs if x["type"] == "merged") == 1
        assert sum(1 for x in evs if x["type"] == "status" and x["new_state"] == "done") == 1
        assert not e.git.worktree_exists(t.id) and not branch_exists(repo, t.id)
        top = [o for o in e.store.merge_ops(t.id)][-1]
        assert top["state"] == "COMPLETED"


INT_CASES = [
    ("integration.after_build", {}, "rebuild"),
    ("integration.gate.during", {"kill": True}, "revalidate"),
    ("integration.after_tags", {}, "land"),
    ("integration.after_cas", {}, "landed"),
    ("integration.after_task_finish", {}, "finish"),
]


@pytest.mark.parametrize("point,arm,first", INT_CASES, ids=[x[0] for x in INT_CASES])
def test_crash_during_integration_then_restart(engine, repo, tmp_path, point, arm, first):
    """Crash at each integration point, restart with a reconciliation that itself crashes after its first step,
    then reconcile twice and run on: both tasks land once, from one candidate, in the recorded order."""
    from workgang.integration import INTEGRATION_ID
    c = Ctx(engine, repo, tmp_path)
    setup_integration(c)
    faults.disarm()
    with faults.armed(point, **arm):
        drive_integration(c)
    assert faults.fired == [point], f"{point} was never reached"
    assert engine.store.merge_ops(open_only=True)
    order = [r["task_id"] for r in engine.store.op_tasks(engine.store.open_merge_op(INTEGRATION_ID)["id"])]
    e = restart(engine)
    with faults.armed("reconcile.after_step"), pytest.raises(SimulatedCrash):
        e.recover()
    e = restart(e)
    e.recover()
    e.recover()
    run(e.wait_idle())
    assert_integration_end_state(e, c)
    iop = [o for o in e.store.merge_ops(INTEGRATION_ID) if o["kind"] == "integration"][-1]
    assert [r["task_id"] for r in e.store.op_tasks(iop["id"])] == order       # the same recorded order
    codes = [x["data"]["code"] for x in e.store.events(INTEGRATION_ID) if x["type"] == "reconcile"]
    assert codes and codes[0] == first, codes


def test_uncrashed_integration_reaches_the_same_end_state(engine, repo, tmp_path):
    c = Ctx(engine, repo, tmp_path)
    setup_integration(c)
    drive_integration(c)
    assert_integration_end_state(engine, c)


def test_crash_during_candidate_cleanup_is_finished_on_restart(engine, repo, tmp_path):
    from test_integration_gate import _failed_op
    op_id = _failed_op(engine, repo, 30)
    with faults.armed("integration.cleanup.during"), pytest.raises(SimulatedCrash):
        engine.integrator.prune(all_=True)
    assert not engine.git.ref_exists(f"refs/heads/workgang/int/{op_id}")
    assert engine.integrator.log_dir(op_id).exists()                  # the crash came before the logs went
    e = restart(engine)
    e.config.data["gate"]["integration_keep_failed"] = 0
    e.recover()                                                       # start-up runs the cleanup again
    assert not e.integrator.log_dir(op_id).exists()


def test_every_fault_point_has_a_crash_test():
    covered = {p for p, _s, _a in CASES} | {"reconcile.after_step"}   # crashed in every case, and in the test above
    covered |= {p for p, _a, _f in INT_CASES} | {"integration.cleanup.during"}
    assert covered == set(faults.POINTS)


def test_fault_points_cost_nothing_and_are_never_armed_by_default():
    assert not faults._armed
    faults.point("land.after_cas")                        # returns: nothing armed
    with pytest.raises(KeyError):
        faults.arm("no.such.point")
    with faults.armed("gate.before", nth=2):
        faults.point("gate.before")                       # first hit passes
        with pytest.raises(SimulatedCrash) as ex:
            faults.point("gate.before")
        assert ex.value.point == "gate.before" and isinstance(ex.value, BaseException)
        assert not isinstance(ex.value, Exception)        # no `except Exception` in the engine swallows it
        faults.point("gate.before")                       # fires once
    assert not faults._armed


def test_kill_runs_the_subprocess_and_kills_it(tmp_path):
    mark = tmp_path / "started"
    code = f"import pathlib, time; pathlib.Path({str(mark)!r}).write_text('1'); time.sleep(60)"
    with faults.armed("gate.during", kill=True), pytest.raises(SimulatedCrash):
        faults.point("gate.during", argv=[sys.executable, "-c", code], settle=3 if sys.platform == "win32" else 1)
    assert mark.exists()                                  # it ran, and did not keep the test waiting 60 s
