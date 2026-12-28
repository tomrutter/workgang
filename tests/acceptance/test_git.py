"""Release 0.3 acceptance: git correctness (T58; review section 7, .workgang/reviews/G1-plan.md).

One named test per release gate:

- two independent tasks finish concurrently without corrupting each other's worktrees;
- conflicting tasks are serialised (overlapping scopes) or produce a clear conflict state (overlap allowed);
- a target-branch change during validation prevents a stale candidate from landing;
- a restart after every merge transition produces a consistent final state;
- rollback restores the target branch to the expected prior commit and records the rollback.

Everything runs on the fake backend in-process, so the tests are deterministic and run the same on Linux, macOS and
Windows. Waits poll with deadlines; nothing sleeps for a fixed time. The crash in the restart test is an in-process
``BaseException`` raised right after a merge record is committed, as a killed process would leave the database."""
import asyncio
import contextlib
import subprocess
import sys
import time

import pytest
import test_recovery as rec
from conftest import git, run
from test_merge_ops import plan_of, restart

from workgang import faults, merge
from workgang.engine import Engine
from workgang.faults import SimulatedCrash
from workgang.integration import INTEGRATION_ID
from workgang.models import InboxType, Mode, Status
from workgang.runner.fake import FakeRunner
from workgang.store import Store


@pytest.fixture(autouse=True)
def _disarm():
    faults.disarm()
    yield
    faults.disarm()


# ==== helpers =====================================================================================================
def new_project(root):
    """A fresh repository and engine under ``root`` (the same set-up as the ``repo`` and ``engine`` fixtures), for
    tests that need one project per case."""
    root.mkdir(parents=True)
    r = root / "proj"
    r.mkdir()
    git(r, "init", "-b", "main")
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "Test")
    (r / "README.md").write_text("hello\n", newline="\n")
    git(r, "add", "-A")
    git(r, "commit", "-m", "init")
    (r / ".workgang").mkdir()
    (r / ".workgang" / "config.toml").write_text(
        f'[git]\nworktree_root = "{(root / "wt").as_posix()}"\n'
        '[gate]\ncommands = ["python -c \\"import sys; sys.exit(0)\\""]\n'
        '[claude]\nrunner = "fake"\n'
        '[questions]\nlive_wait_min_attended = 0\n', newline="\n")
    e = Engine(r, runner=FakeRunner())
    e.init_project()
    e.sync_from_files()
    return r, e


async def until(engine, pred, what, timeout=60.0):
    """Tick the engine until ``pred()`` holds; fail after ``timeout`` seconds."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        await engine.tick()
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def ref_exists(repo, ref):
    return subprocess.run(["git", "rev-parse", "--verify", "--quiet", ref], cwd=repo, capture_output=True,
                          check=False).returncode == 0


def subject_on(repo, ref, subject):
    if not ref_exists(repo, ref):
        return False
    return subject in git(repo, "log", "--format=%s", ref).splitlines()


def no_conflict_markers_on_main(repo):
    for sha in git(repo, "rev-list", "main").split():
        p = subprocess.run(["git", "grep", "-l", "-e", "<<<<<<<", "-e", ">>>>>>>", sha], cwd=repo,
                           capture_output=True, text=True, check=False)
        assert p.returncode == 1, f"conflict markers on main at {sha}: {p.stdout}"


def status_ids(engine, task_id, state):
    return [e["id"] for e in engine.store.events(task_id) if e["type"] == "status" and e["new_state"] == state]


def assert_repo_healthy(repo):
    assert subprocess.run(["git", "fsck", "--no-progress"], cwd=repo, capture_output=True,
                          check=False).returncode == 0
    assert git(repo, "status", "--porcelain") == ""


# ==== 1. independent tasks in parallel ===========================================================================
def _independent(name):
    return (f"fake: write src/{name}/one.txt {name} one\n"
            f"fake: commit {name}: first\n"
            f"fake: write src/{name}/two.txt {name} two\n"     # left uncommitted until the session ends
            "fake: wait_mail 120")


def test_two_independent_tasks_finish_concurrently_without_corrupting_each_others_worktrees(engine, repo):
    engine.set_max_parallel(2)
    p = plan_of(engine)
    a = engine.create_task(p.id, "Alpha", "build", _independent("alpha"), scope=["src/alpha/**"])
    b = engine.create_task(p.id, "Beta", "build", _independent("beta"), scope=["src/beta/**"])
    names = {a.id: "alpha", b.id: "beta"}
    other = {a.id: b.id, b.id: a.id}
    start = git(repo, "rev-parse", "main")

    def parked(tid):   # the session committed, wrote its loose file and waits for a message
        return (subject_on(repo, f"refs/heads/workgang/{tid}", f"{names[tid]}: first")
                and (engine.git.worktree_path(tid) / "src" / names[tid] / "two.txt").exists())

    async def go():
        await until(engine, lambda: parked(a.id) and parked(b.id), "both sessions to be mid-work")
        # both sessions are live at the same moment, each in its own worktree with only its own work
        assert {engine.store.task(t).status for t in (a.id, b.id)} == {Status.RUNNING}
        assert engine.git.worktree_path(a.id) != engine.git.worktree_path(b.id)
        for tid in (a.id, b.id):
            wt = engine.git.worktree_path(tid)
            n, o = names[tid], names[other[tid]]
            assert git(wt, "rev-parse", "--abbrev-ref", "HEAD") == f"workgang/{tid}"
            assert git(wt, "status", "--porcelain", "--untracked-files=all").splitlines() == [f"?? src/{n}/two.txt"]
            assert git(wt, "diff", "--name-only", f"{start}..HEAD").splitlines() == [f"src/{n}/one.txt"]
            assert not (wt / "src" / o).exists()
        assert git(repo, "rev-parse", "main") == start and not (repo / "src").exists()
        # release both at once: they finish together and the merge gate takes them one after the other
        assert engine.send_message(a.id, "finish now") == "live"
        assert engine.send_message(b.id, "finish now") == "live"
        await engine.wait_idle()

    run(go())

    ops = {}
    for tid, n in names.items():
        task = engine.store.task(tid)
        assert task.status == Status.DONE and task.fix_attempts == 0
        for f in ("one", "two"):
            assert (repo / "src" / n / f"{f}.txt").read_text().strip() == f"{n} {f}"
        assert git(repo, "log", "--format=%s", "main").splitlines().count(f"{n}: first") == 1
        (op,) = engine.store.merge_ops(tid)
        assert op["state"] == "COMPLETED" and op["landed_sha"] == op["validated_sha"]
        # what each task landed is its own work and nothing of the other's
        assert sorted(engine.git.files_between(op["expected_old"], op["landed_sha"])) == [
            f"src/{n}/one.txt", f"src/{n}/two.txt"]
        assert not engine.git.worktree_exists(tid) and not ref_exists(repo, f"refs/heads/workgang/{tid}")
        ops[tid] = op
    first, second = sorted(ops.values(), key=lambda o: status_ids(engine, o["task_id"], "done")[0])
    assert first["expected_old"] == start
    assert engine.git.is_ancestor(first["landed_sha"], second["expected_old"])    # the second went on top
    assert engine.git.is_ancestor(second["landed_sha"], "main")
    assert len([ln for ln in git(repo, "worktree", "list", "--porcelain").splitlines()
                if ln.startswith("worktree ")]) == 1                      # only the primary checkout is left
    assert_repo_healthy(repo)
    assert not [i for i in engine.store.inbox() if i.open]
    rec.assert_events_legal(engine)


# ==== 2. conflicting tasks =======================================================================================
def test_conflicting_tasks_with_overlapping_scopes_are_serialised(engine, repo):
    """By default (``scope.avoid_overlap``) two tasks that may write the same file never run at the same time: the
    second starts from a main that already has the first, so its change lands without a conflict."""
    engine.set_max_parallel(2)
    p = plan_of(engine)
    a = engine.create_task(p.id, "Alpha", "build", "fake: write src/shared.txt alpha\nfake: commit alpha shared",
                           scope=["src/shared.txt"])
    b = engine.create_task(p.id, "Beta", "build", "fake: write src/shared.txt beta\nfake: commit beta shared",
                           scope=["src/shared.txt"])
    engine.refresh()
    held = engine.schedule()
    assert held.start == [a.id] and held.reasons[b.id]["rule"] == "scope_overlap"

    run(engine.wait_idle())

    for t in (a, b):
        task = engine.store.task(t.id)
        assert task.status == Status.DONE and task.fix_attempts == 0
        assert [o["state"] for o in engine.store.merge_ops(t.id)] == ["COMPLETED"]
    # one after the other: the second started only once the first had landed
    assert status_ids(engine, a.id, "done")[0] < status_ids(engine, b.id, "running")[0]
    (op_a,), (op_b,) = engine.store.merge_ops(a.id), engine.store.merge_ops(b.id)
    assert engine.git.is_ancestor(op_a["landed_sha"], op_b["base_sha"])
    assert (repo / "src" / "shared.txt").read_text().strip() == "beta"
    log = git(repo, "log", "--format=%s", "main").splitlines()
    assert log.count("alpha shared") == 1 and log.count("beta shared") == 1
    no_conflict_markers_on_main(repo)
    assert_repo_healthy(repo)
    rec.assert_events_legal(engine)


def test_conflicting_tasks_allowed_to_overlap_produce_a_clear_conflict_state(engine, repo):
    """With ``scope.avoid_overlap = false`` both run at once and edit the same file. The first lands; the second's
    rebase conflicts: nothing of it reaches main, the rebase is aborted, its work stays on its branch, the session
    is told about the conflict, and once its fix attempts are used up the task stops in ``error`` with an inbox item
    that names the conflicting file."""
    engine.set_max_parallel(2)
    engine.config.data.setdefault("scope", {})["avoid_overlap"] = False
    engine.config.data["gate"]["max_fix_attempts"] = 1
    p = plan_of(engine)
    body = "fake: write src/shared.txt {0}\nfake: commit {0} shared\nfake: wait_mail 120"
    a = engine.create_task(p.id, "Alpha", "build", body.format("alpha"), scope=["src/shared.txt"])
    b = engine.create_task(p.id, "Beta", "build", body.format("beta"), scope=["src/shared.txt"])

    async def go():
        await until(engine, lambda: subject_on(repo, f"refs/heads/workgang/{a.id}", "alpha shared")
                    and subject_on(repo, f"refs/heads/workgang/{b.id}", "beta shared"), "both to commit")
        assert engine.send_message(a.id, "finish now") == "live"
        await until(engine, lambda: engine.store.task(a.id).status == Status.DONE, f"{a.id} to land")
        nonlocal after_a
        after_a = git(repo, "rev-parse", "main")
        assert engine.send_message(b.id, "finish now") == "live"
        await engine.wait_idle()

    after_a = ""
    run(go())

    assert engine.store.task(a.id).status == Status.DONE
    assert (repo / "src" / "shared.txt").read_text().strip() == "alpha"
    task = engine.store.task(b.id)
    assert task.status == Status.ERROR and task.fix_attempts == 1
    ops = engine.store.merge_ops(b.id)
    assert ops and all(o["state"] == "FAILED_CONFLICT" for o in ops) and len(ops) == 2
    assert all("src/shared.txt" in o["error"] for o in ops)
    failed = [e for e in engine.store.events(b.id) if e["type"] == "gate_failed"]
    assert failed and all(e["data"]["stage"] == "rebase" for e in failed)
    # the session was sent back once with the conflict, then the task stopped and asked
    feedback = [c["message"] for c in engine.runner.calls if c["task"] == b.id][1]
    assert "conflict" in feedback.lower() and "src/shared.txt" in feedback
    items = [i for i in engine.store.inbox() if i.task_id == b.id and i.open]
    assert items and items[0].type == InboxType.ERROR and "src/shared.txt" in str(items[0].payload)
    # nothing of the conflicting task reached main, and main never held a half-applied change
    assert "beta shared" not in git(repo, "log", "--format=%s", "main").splitlines()
    assert not [f for f in git(repo, "diff", "--name-only", after_a, "main").splitlines() if f.startswith("src/")]
    assert not ref_exists(repo, f"refs/tags/workgang/pre-{b.id}")
    no_conflict_markers_on_main(repo)
    assert_repo_healthy(repo)
    # its work is intact on its branch, and its worktree is not left mid-rebase
    wt = engine.git.worktree_path(b.id)
    assert subject_on(repo, f"refs/heads/workgang/{b.id}", "beta shared")
    assert not merge._rebase_in_progress(engine.git, wt)
    assert (wt / "src" / "shared.txt").read_text().strip() == "beta"
    rec.assert_events_legal(engine)


# ==== 3. main moves while a candidate is validated ===============================================================
@pytest.mark.parametrize("when", ["during_the_gate", "before_the_compare_and_swap"])
def test_target_branch_change_during_validation_never_lands_the_stale_candidate(engine, repo, tmp_path,
                                                                                monkeypatch, when):
    candidates = tmp_path / "candidates.txt"
    script = tmp_path / "gate.py"
    script.write_text(
        "import os, pathlib, subprocess\n"
        f"REPO = pathlib.Path({str(repo)!r})\n"
        f"C = pathlib.Path({str(candidates)!r})\n"
        "head = subprocess.run(['git', 'rev-parse', 'HEAD'], capture_output=True, text=True, check=True).stdout\n"
        "first = not C.exists()\n"
        "with C.open('a', encoding='utf-8') as f:\n"
        "    f.write(head.strip() + '\\n')\n"
        f"if first and {when == 'during_the_gate'!r}:\n"
        "    (REPO / 'outside.txt').write_text('outside\\n', newline='\\n')\n"
        "    subprocess.run(['git', 'add', 'outside.txt'], cwd=REPO, check=True, capture_output=True)\n"
        "    subprocess.run(['git', 'commit', '-m', 'outside commit'], cwd=REPO, check=True, capture_output=True)\n",
        newline="\n")
    engine.config.data["gate"]["commands"] = [f'"{sys.executable}" "{script}"']
    if when == "before_the_compare_and_swap":
        # main moves after the gate passed and the early check, just before the swap: the swap itself must refuse
        real, moved = merge._fault, []

        def fault(name):
            if name == "land.before_cas" and not moved:
                moved.append(name)
                (repo / "outside.txt").write_text("outside\n", newline="\n")
                git(repo, "add", "outside.txt")
                git(repo, "commit", "-m", "outside commit")
            real(name)

        monkeypatch.setattr(merge, "_fault", fault)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Feature", "build", "fake: write src/f.txt feature\nfake: commit add f")
    start = git(repo, "rev-parse", "main")

    run(engine.wait_idle())

    task = engine.store.task(t.id)
    assert task.status == Status.DONE and task.fix_attempts == 0
    stale, fresh = candidates.read_text().split()          # validated twice: once per main
    assert stale != fresh
    outside = git(repo, "log", "--format=%H", "--grep", "outside commit", "main")
    (op,) = engine.store.merge_ops(t.id)
    assert op["state"] == "COMPLETED" and op["main_moves"] == 1
    assert op["landed_sha"] == op["validated_sha"] == fresh and op["expected_old"] == outside
    validated = [e["data"]["validated_sha"] for e in engine.store.merge_op_events(op["id"])
                 if e["type"] == "merge_step" and e["data"].get("validated_sha")]
    assert validated == [stale, fresh]                     # the stale candidate had passed the gate
    order = [e["new_state"] for e in engine.store.merge_op_events(op["id"])
             if e["type"] == "merge_step" and e["new_state"]]
    assert order[order.index("MAIN_MOVED") + 1] == "REBASING"
    (moved_ev,) = [e for e in engine.store.events(t.id) if e["type"] == "merge_op"]
    assert moved_ev["data"]["code"] == "main_moved" and moved_ev["data"]["candidate"] == stale
    assert moved_ev["data"]["expected_old"] == start
    # the stale candidate never landed, not even for a moment: main never pointed at it
    assert not engine.git.is_ancestor(stale, "main")
    assert stale not in git(repo, "reflog", "show", "--format=%H", "refs/heads/main").split()
    # the fresh candidate went on top of the outside change, which is kept, and the rollback point is that main
    assert engine.git.is_ancestor(outside, fresh) and engine.git.is_ancestor(fresh, "main")
    assert git(repo, "rev-parse", f"workgang/pre-{t.id}") == outside
    assert (repo / "outside.txt").read_text().strip() == "outside"
    assert (repo / "src" / "f.txt").read_text().strip() == "feature"
    assert_repo_healthy(repo)
    assert not [i for i in engine.store.inbox() if i.open]
    rec.assert_events_legal(engine)


# ==== 4. restart after every merge transition ====================================================================
class CrashAfterRecord:
    """Count every merge-operation record (a new op or a step, intent or observed) and, when armed with ``n``,
    raise :class:`SimulatedCrash` right after the ``n``-th one is committed: the database is left exactly as a
    process killed at that transition leaves it."""

    def __init__(self, monkeypatch):
        self.n = 0
        self.count = 0
        self.pending = False
        self.fired = ""
        self.labels: list[str] = []
        hook = self
        insert, update, transaction = Store.insert_merge_op, Store.update_merge_op, Store.transaction

        def counted(fn):
            def wrapper(store, *a, **kw):
                out = fn(store, *a, **kw)
                hook.count += 1
                hook.labels.append(f"{out['id']} {out['state']} ({kw.get('phase', 'intent')})")
                if hook.n and hook.count == hook.n:
                    hook.fired = f"record {hook.n}: {out['id']} {out['state']} ({kw.get('phase', 'intent')})"
                    if store._tx_depth:
                        hook.pending = True     # raise once the enclosing transaction has committed
                    else:
                        raise SimulatedCrash(f"merge record {hook.n}")
                return out
            return wrapper

        @contextlib.contextmanager
        def tx(store):
            with transaction(store):
                yield
            if hook.pending and not store._tx_depth:
                hook.pending = False
                raise SimulatedCrash(f"merge record {hook.n}")

        monkeypatch.setattr(Store, "insert_merge_op", counted(insert))
        monkeypatch.setattr(Store, "update_merge_op", counted(update))
        monkeypatch.setattr(Store, "transaction", tx)

    def arm(self, n):
        self.n, self.count, self.pending, self.fired, self.labels = n, 0, False, "", []

    def disarm(self):
        self.n, self.pending = 0, False


def _setup_integration(c):
    rec._gate(c)
    c.engine.config.data["gate"]["integration_commands"] = [f'"{sys.executable}" -c "print(3)"']
    c.tasks = [c.engine.create_task(plan_of(c.engine).id, "Feature", "build", rec.INT_FEATURE)]


def _assert_integration_end_state(e, c):
    repo, t = c.repo, c.tasks[0]
    assert git(repo, "status", "--porcelain") == ""
    assert not e.store.merge_ops(open_only=True)
    assert [i for i in e.store.inbox() if i.open] == []
    rec.assert_events_legal(e)
    task = e.store.task(t.id)
    assert task.status == Status.DONE and task.fix_attempts == 0
    assert (repo / "src" / "f.txt").read_text().strip() == "feature"
    log = git(repo, "log", "--format=%s", "main").splitlines()
    assert log.count("add f") == 1 and sum(1 for s in log if s.startswith(f"workgang: {t.id} done")) == 1
    evs = e.store.events(t.id)
    assert sum(1 for x in evs if x["type"] == "merged") == 1
    assert sum(1 for x in evs if x["type"] == "status" and x["new_state"] == "done") == 1
    iops = [o for o in e.store.merge_ops(INTEGRATION_ID) if o["kind"] == "integration"]
    assert iops and iops[-1]["state"] == "COMPLETED" and all(o["state"] == "ABORTED" for o in iops[:-1])
    assert e.git.is_ancestor(iops[-1]["landed_sha"], "main")
    assert not e.git.worktree_exists(t.id) and not rec.branch_exists(repo, t.id)


def _drive(c, scenario, hook):
    """Run the scenario on the first engine until it ends or the armed crash kills it."""
    with contextlib.suppress(SimulatedCrash):
        if scenario == "rollback":
            run(c.engine.rollback(c.tasks[0].id))
        run(c.engine.wait_idle())
        if scenario == "pr" and not hook.fired:   # someone merges the pull request
            run(rec.merge_pr(c, c.engine))
            run(c.engine.wait_idle())


SETUPS = {"merge": rec.setup_merge, "pr": rec.setup_pr, "rollback": rec.setup_rollback,
          "integration": _setup_integration}
# How many merge records (transitions, intent or observed) each scenario writes on an uncrashed run. The reference
# test below checks these numbers, so a new transition gets its own crash case. One case per transition keeps each
# test short (CI runs with a per-test timeout) and spreads them over the workers.
TRANSITIONS = {"merge": 12, "pr": 14, "rollback": 5, "integration": 20}
CASES = [(s, n) for s, count in TRANSITIONS.items() for n in range(1, count + 1)]


def _scenario(tmp_path, scenario, i=0):
    repo, engine = new_project(tmp_path / f"run{i}")
    c = rec.Ctx(engine, repo, repo.parent)
    SETUPS[scenario](c)
    return c


def _check(e, c, scenario):
    if scenario == "integration":
        _assert_integration_end_state(e, c)
    else:
        rec.assert_end_state(e, c, scenario)


@pytest.mark.parametrize("scenario", list(SETUPS))
def test_every_merge_transition_has_a_restart_case(tmp_path, monkeypatch, scenario):
    """The reference: an uncrashed run writes exactly the transitions the crash cases cover, and ends in the state
    they assert."""
    hook = CrashAfterRecord(monkeypatch)
    c = _scenario(tmp_path, scenario)
    hook.arm(0)
    _drive(c, scenario, hook)
    if scenario == "pr":
        rec.finish_pr(c, c.engine)
    assert hook.count == TRANSITIONS[scenario], hook.labels
    _check(c.engine, c, scenario)


@pytest.mark.parametrize("scenario,n", CASES, ids=[f"{s}-{n}" for s, n in CASES])
def test_restart_after_every_merge_transition_reaches_a_consistent_final_state(tmp_path, monkeypatch, scenario, n):
    """The scenario runs on a fresh project, the process "dies" right after its ``n``-th merge transition is
    committed, and a new engine on the same repository and database recovers and runs on. The end state is the
    uncrashed one: the work landed (or rolled back) exactly once, main at a validated commit, every op closed,
    nothing left in the inbox, the worktree and branch gone, and only legal transitions recorded. A further restart
    changes nothing."""
    hook = CrashAfterRecord(monkeypatch)
    c = _scenario(tmp_path, scenario, n)
    hook.arm(n)
    _drive(c, scenario, hook)
    assert hook.fired, f"transition {n} was never reached"
    hook.disarm()
    e = restart(c.engine)
    e.recover()
    run(e.wait_idle())
    if scenario == "pr":
        rec.finish_pr(c, e)
    try:
        _check(e, c, scenario)
    except AssertionError as ex:
        raise AssertionError(f"after a crash at {hook.fired}: {ex}") from ex
    main = git(c.repo, "rev-parse", "main")
    e2 = restart(e)
    e2.recover()
    run(e2.wait_idle())
    assert git(c.repo, "rev-parse", "main") == main
    assert not e2.store.merge_ops(open_only=True)


# ==== 5. rollback ================================================================================================
def test_rollback_restores_the_target_branch_to_the_expected_prior_commit_and_records_it(engine, repo):
    p = plan_of(engine)
    x = engine.create_task(p.id, "X", "build", "fake: write src/x.txt x\nfake: commit add x")
    run(engine.wait_idle())
    assert engine.store.task(x.id).status == Status.DONE
    a = engine.create_task(p.id, "A", "build", "fake: write src/a.txt a\nfake: commit add a")
    b = engine.create_task(p.id, "B", "build", "fake: write src/b.txt b\nfake: commit add b", depends_on=[a.id])
    prior = git(repo, "rev-parse", "main")          # main just before A lands, as the test sees it
    prior_tree = git(repo, "rev-parse", "main^{tree}")
    run(engine.wait_idle())
    assert engine.store.task(a.id).status == engine.store.task(b.id).status == Status.DONE
    old = git(repo, "rev-parse", "main")
    engine.set_mode(Mode.PAUSED)                    # the reopened tasks stay ready instead of running again

    reopened = run(engine.rollback(a.id))

    # main is back at the expected prior commit, by a recorded compare-and-swap, and the checkout followed it
    assert git(repo, "rev-parse", "main") == prior and git(repo, "rev-parse", "main^{tree}") == prior_tree
    assert not (repo / "src" / "a.txt").exists() and not (repo / "src" / "b.txt").exists()
    assert (repo / "src" / "x.txt").read_text().strip() == "x"
    assert_repo_healthy(repo)
    assert sorted(reopened) == sorted([a.id, b.id])
    assert engine.store.task(a.id).status == Status.READY and engine.store.task(x.id).status == Status.DONE
    assert engine.store.task(b.id).status in (Status.READY, Status.BLOCKED)
    # the rollback is recorded: an operation, an event with both SHAs, the reflog, the ledger and the tags
    (op,) = [o for o in engine.store.merge_ops(a.id) if o["kind"] == "rollback"]
    assert op["state"] == "COMPLETED" and op["expected_old"] == old and op["landed_sha"] == prior
    (ev,) = [e for e in engine.store.events(a.id) if e["type"] == "rollback"]
    assert ev["data"]["from_sha"] == old and ev["data"]["to_sha"] == prior and ev["commit_sha"] == prior
    assert ev["op_id"] == op["id"] and ev["actor"] == "user" and ev["reason"]
    assert sorted(ev["data"]["reopened"]) == sorted([a.id, b.id])
    removed = {c["sha"] for c in ev["data"]["removed"]}
    assert old in removed and prior not in removed
    assert set(git(repo, "rev-list", f"{prior}..{old}").split()) == removed
    assert f"workgang: roll back {a.id} ({op['id']})" in git(repo, "reflog", "-1", "--format=%gs", "main")
    kinds = {c["task_id"]: c["kind"] for c in engine.store.commits() if c["task_id"] in (a.id, b.id, x.id)}
    assert kinds[a.id] == kinds[b.id] == "rolled_back" and kinds[x.id] != "rolled_back"
    assert not ref_exists(repo, f"refs/tags/workgang/pre-{a.id}")
    assert not ref_exists(repo, f"refs/tags/workgang/pre-{b.id}")
    assert ref_exists(repo, f"refs/tags/workgang/pre-{x.id}")
    rec.assert_events_legal(engine)
    # the record survives a restart, and a restart doesn't redo or undo anything
    e2 = restart(engine)
    e2.recover()
    run(e2.wait_idle())
    assert git(repo, "rev-parse", "main") == prior
    assert len([e for e in e2.store.events(a.id) if e["type"] == "rollback"]) == 1
    assert [o["state"] for o in e2.store.merge_ops(a.id) if o["kind"] == "rollback"] == ["COMPLETED"]
    assert not e2.store.merge_ops(open_only=True)
