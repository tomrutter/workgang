"""Rollback guarantees and limits (T11): rollback is a recorded merge operation of kind ``rollback``. It moves main
back to a task's rollback point with a compare-and-swap plus ``read-tree`` (never ``reset --hard``), reopens the
right tasks, records a ``rollback`` event with both SHAs, refuses to touch clashing uncommitted edits, and is
reconciled after a crash."""
import contextlib
import itertools
import subprocess

import pytest
from conftest import git, run
from test_merge_ops import Crash, plan_of, reconcile_codes, restart, steps

from workgang import merge
from workgang.merge import OpState as S
from workgang.models import InboxType, Mode, Status


def chain(engine):
    """X lands first, then A, then B (each depends on the one before). Returns them with main before A."""
    p = plan_of(engine)
    x = engine.create_task(p.id, "X", "build")
    a = engine.create_task(p.id, "A", "build", depends_on=[x.id])
    b = engine.create_task(p.id, "B", "build", depends_on=[a.id])
    run(engine.wait_idle())
    for t in (x, a, b):
        assert engine.store.task(t.id).status == Status.DONE
    engine.set_mode(Mode.PAUSED)   # reopened tasks stay ready instead of running again
    return x, a, b


def tag_sha(repo, task_id):
    p = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/tags/workgang/pre-{task_id}"], cwd=repo,
                       capture_output=True, text=True, check=False)
    return p.stdout.strip()


def rollback_events(engine, task_id):
    return [e for e in engine.store.events(task_id) if e["type"] == "rollback"]


def assert_rolled_back(e, repo, x, a, b, base, old):
    """The end state of a rollback of A, however it got there (directly, or across a crash and a restart)."""
    assert git(repo, "rev-parse", "main") == base                               # main is at the expected prior commit
    assert git(repo, "status", "--porcelain") == ""                             # checkout followed main
    assert not (repo / "fake" / f"{a.id}.txt").exists() and not (repo / "fake" / f"{b.id}.txt").exists()
    assert (repo / "fake" / f"{x.id}.txt").exists()                             # work before A stays
    assert e.store.task(a.id).status == Status.READY
    assert e.store.task(b.id).status in (Status.READY, Status.BLOCKED)        # reopened; waits on A again
    assert e.store.task(x.id).status == Status.DONE                             # landed before A: not reopened
    assert tag_sha(repo, a.id) == "" and tag_sha(repo, b.id) == "" and tag_sha(repo, x.id)
    (ev,) = rollback_events(e, a.id)                                            # recorded once
    assert ev["data"]["from_sha"] == old and ev["data"]["to_sha"] == base and ev["commit_sha"] == base
    assert sorted(ev["data"]["reopened"]) == sorted([a.id, b.id]) and ev["data"]["to_before"] == a.id
    assert ev["actor"] == "user" and ev["reason"] and ev["op_id"]
    (op,) = [o for o in e.store.merge_ops(a.id) if o["kind"] == "rollback"]
    assert op["id"] == ev["op_id"] and op["state"] == "COMPLETED" and op["finished_at"]
    assert op["base_sha"] == op["landed_sha"] == base and op["expected_old"] == old
    order = [s["new_state"] for s in steps(e, op["id"]) if s["new_state"]]
    assert order[0] == "QUEUED" and order[-1] == "COMPLETED" and "LANDED" in order
    for p, q in itertools.pairwise(order):
        assert q == p or S(q) in merge.OP_TRANSITIONS[S(p)]
    kinds = {c["task_id"]: c["kind"] for c in e.store.commits() if c["task_id"] in (a.id, b.id, x.id)}
    assert kinds.get(a.id) == "rolled_back" and kinds.get(b.id) == "rolled_back" and kinds.get(x.id) != "rolled_back"
    return op, ev


def test_rollback_restores_main_reopens_the_right_tasks_and_records_both_shas(engine, repo):
    x, a, b = chain(engine)
    base, old = git(repo, "rev-parse", f"workgang/pre-{a.id}"), git(repo, "rev-parse", "main")

    reopened = run(engine.rollback(a.id))

    assert sorted(reopened) == sorted([a.id, b.id])
    op, ev = assert_rolled_back(engine, repo, x, a, b, base, old)
    removed = {c["sha"] for c in ev["data"]["removed"]}
    assert ev["data"]["removed_count"] == len(removed) > 0 and old in removed and base not in removed
    status = [s for s in engine.store.events(a.id) if s["type"] == "status" and s["new_state"] == "ready"]
    assert status[-1]["op_id"] == op["id"] and status[-1]["data"]["code"] == "rollback"
    # main moved by a compare-and-swap with a reflog message naming the operation, not by a reset
    assert f"workgang: roll back {a.id} ({op['id']})" in git(repo, "reflog", "-1", "--format=%gs", "main")
    run(engine.wait_idle())                                                     # paused: nothing restarts
    assert engine.store.task(a.id).status == Status.READY


def test_rollback_keeps_uncommitted_edits_elsewhere(engine, repo):
    x, a, b = chain(engine)
    base = git(repo, "rev-parse", f"workgang/pre-{a.id}")
    (repo / "README.md").write_text("my edit\n")
    (repo / "scratch.txt").write_text("untracked\n")
    git(repo, "add", "README.md")
    (repo / "README.md").write_text("my edit, more\n")                         # staged and unstaged

    run(engine.rollback(a.id))

    assert git(repo, "rev-parse", "main") == base
    assert (repo / "README.md").read_text() == "my edit, more\n"
    assert (repo / "scratch.txt").read_text() == "untracked\n"
    assert not (repo / "fake" / f"{a.id}.txt").exists()
    (op,) = [o for o in engine.store.merge_ops(a.id) if o["kind"] == "rollback"]
    assert op["checkout_synced"] == 1


@pytest.mark.parametrize("edit", ["modified", "untracked_recreated"])
def test_rollback_refuses_when_uncommitted_edits_clash(engine, repo, edit):
    x, a, b = chain(engine)
    old = git(repo, "rev-parse", "main")
    target = repo / "fake" / f"{a.id}.txt"
    target.write_text("my local change\n")
    if edit == "untracked_recreated":   # a path the rollback deletes, re-created as an untracked edit
        git(repo, "rm", "--cached", "-q", f"fake/{a.id}.txt")

    with pytest.raises(ValueError, match="uncommitted changes"):
        run(engine.rollback(a.id))

    assert git(repo, "rev-parse", "main") == old                               # nothing moved
    assert target.read_text() == "my local change\n"                            # the edit is intact
    assert engine.store.task(a.id).status == Status.DONE and engine.store.task(b.id).status == Status.DONE
    assert tag_sha(repo, a.id) and tag_sha(repo, b.id) and not rollback_events(engine, a.id)
    (op,) = [o for o in engine.store.merge_ops(a.id) if o["kind"] == "rollback"]
    assert op["state"] == "FAILED_POLICY" and f"fake/{a.id}.txt" in op["error"] and op["finished_at"]


def test_rollback_needs_a_rollback_point_and_main_on_main(engine, repo):
    x, a, b = chain(engine)
    with pytest.raises(ValueError, match="no rollback point"):
        run(engine.rollback("T999"))
    git(repo, "checkout", "-q", "-b", "elsewhere")
    with pytest.raises(ValueError, match="not on main"):
        run(engine.rollback(a.id))
    git(repo, "checkout", "-q", "main")
    assert engine.store.task(a.id).status == Status.DONE
    # pull-request mode makes no rollback point, so a task landed by pull request can't be rolled back here
    git(repo, "tag", "-d", f"workgang/pre-{b.id}")
    with pytest.raises(ValueError, match="no rollback point"):
        run(engine.rollback(b.id))


def test_rollback_warns_about_unfinished_tasks_that_hold_rolled_back_work(engine, repo):
    x, a, b = chain(engine)
    c = engine.create_task(plan_of(engine).id, "C", "build")
    engine.git.create_worktree(c.id)                                            # branched from main, after A and B

    run(engine.rollback(a.id))

    (ev,) = rollback_events(engine, a.id)
    assert ev["data"]["in_flight"] == [c.id]
    warn = [e for e in engine.store.events(a.id) if e["type"] == "warning"]
    assert any(c.id in w["data"]["text"] for w in warn)


# ---- crashes and restart (design T2 section 5, rollback row; fault points 25 and 26) ----------------------------
@contextlib.contextmanager
def crash_at(point):
    real = merge._fault
    hits = []

    def fault(name):
        if name == point:
            hits.append(name)
            raise Crash(name)

    merge._fault = fault
    try:
        yield
    finally:
        merge._fault = real
    assert hits, f"never reached {point}"


def crash_rollback(engine, task_id, point):
    with crash_at(point), pytest.raises(Crash):
        run(engine.rollback(task_id))


@pytest.mark.parametrize("point,state,code", [
    ("rollback.before_cas", "LANDING", "retry"),        # nothing moved yet: the compare-and-swap is retried
    ("rollback.after_cas", "LANDING", "rolled_back"),   # main moved, nothing recorded: the move is recorded
    ("rollback.after_tags", "LANDED", "finish"),        # half the bookkeeping done: the rest runs once
])
def test_crash_during_rollback_is_reconciled_on_restart(engine, repo, point, state, code):
    x, a, b = chain(engine)
    base, old = git(repo, "rev-parse", f"workgang/pre-{a.id}"), git(repo, "rev-parse", "main")
    crash_rollback(engine, a.id, point)
    op = engine.store.open_merge_op(a.id)
    assert op["kind"] == "rollback" and op["state"] == state

    e2 = restart(engine)
    e2.recover()
    e3 = restart(e2)            # a second start before anything resumed reaches the same end state
    e3.recover()
    run(e3.wait_idle())

    assert_rolled_back(e3, repo, x, a, b, base, old)
    assert reconcile_codes(e3, a.id)[0] == code


def test_crash_during_rollback_then_main_moved_elsewhere_stops_and_asks(engine, repo):
    x, a, b = chain(engine)
    base = git(repo, "rev-parse", f"workgang/pre-{a.id}")
    crash_rollback(engine, a.id, "rollback.before_cas")
    (repo / "outside.txt").write_text("x")
    git(repo, "add", "outside.txt")
    git(repo, "commit", "-q", "-m", "outside commit")
    outside = git(repo, "rev-parse", "main")

    e2 = restart(engine)
    e2.recover()
    run(e2.wait_idle())

    assert git(repo, "rev-parse", "main") == outside                           # left alone
    assert e2.store.task(a.id).status == Status.DONE and tag_sha(repo, a.id)
    (op,) = [o for o in e2.store.merge_ops(a.id) if o["kind"] == "rollback"]
    assert op["state"] == "FAILED_POLICY" and reconcile_codes(e2, a.id) == ["main_moved"]
    items = [i for i in e2.store.inbox() if i.task_id == a.id and i.type == InboxType.ERROR]
    assert items and items[0].payload["kind"] == "rollback"
    assert not rollback_events(e2, a.id)
    run(e2.rollback(a.id))                                                     # asking again works
    assert git(repo, "rev-parse", "main") == base                              # limit: later commits leave main too
    assert not (repo / "outside.txt").exists()
    assert e2.store.task(a.id).status == Status.READY


def test_retried_rollback_after_restart_still_refuses_clashing_edits(engine, repo):
    x, a, b = chain(engine)
    old = git(repo, "rev-parse", "main")
    crash_rollback(engine, a.id, "rollback.before_cas")
    (repo / "fake" / f"{a.id}.txt").write_text("edited while Workgang was down\n")

    e2 = restart(engine)
    e2.recover()
    run(e2.wait_idle())

    assert git(repo, "rev-parse", "main") == old
    assert (repo / "fake" / f"{a.id}.txt").read_text() == "edited while Workgang was down\n"
    (op,) = [o for o in e2.store.merge_ops(a.id) if o["kind"] == "rollback"]
    assert op["state"] == "FAILED_POLICY" and e2.store.task(a.id).status == Status.DONE
    assert any(i.payload.get("kind") == "rollback" for i in e2.store.inbox() if i.task_id == a.id)
