"""Durable merge operations (T6): the record of each op, its states and SHAs, retries and cancel."""
import pytest
from conftest import git, run

from workgang import merge
from workgang.gitops import GitError
from workgang.merge import OpState as S
from workgang.models import Status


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
