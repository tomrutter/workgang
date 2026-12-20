"""Integration candidates (T19; design .workgang/reviews/T18.md): the combined change is checked before main moves."""
import asyncio
import json
import sys
import time

from conftest import git, run
from test_merge_ops import plan_of

from workgang import cli
from workgang.integration import INTEGRATION_ID, RED_MAIN, VERIFIED
from workgang.merge import OpState as S
from workgang.models import InboxType, Status

A = "fake: write a.txt A\nfake: commit add a"
B = "fake: write b.txt B\nfake: commit add b"


def _script(tmp_path, name, body):
    p = tmp_path / name
    p.write_text(body, newline="\n")
    return f'"{sys.executable}" "{p}"'


def not_both(engine, tmp_path, counter=True):
    """An integration check that fails when a.txt and b.txt are both in the tree (each passes alone)."""
    runs = tmp_path / "int_runs"
    cmd = _script(tmp_path, "not_both.py",
                  "import pathlib, sys\n"
                  f"r = pathlib.Path({str(runs)!r})\n"
                  "r.write_text(str(int(r.read_text()) + 1 if r.exists() else 1))\n"
                  "sys.exit(1 if pathlib.Path('a.txt').exists() and pathlib.Path('b.txt').exists() else 0)\n")
    engine.config.data["gate"]["integration_commands"] = [cmd]
    return runs


def int_ops(engine):
    return [o for o in engine.store.merge_ops(INTEGRATION_ID) if o["kind"] == "integration"]


def task_op(engine, task_id):
    return [o for o in engine.store.merge_ops(task_id) if o["kind"] != "rollback"][-1]


async def queued_together(engine, *task_ids, timeout=90.0):
    """Hold the integration lock (as if a run were in progress) until every task waits in the queue: they then
    share the next candidate."""
    async with engine.integration_lock:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            await engine.tick()
            ops = [engine.store.open_merge_op(t) for t in task_ids]
            if all(o is not None and o["state"] == str(S.AWAITING_INTEGRATION) for o in ops):
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("tasks did not reach the integration queue")
    await engine.wait_idle()


def main_files(repo):
    return set(git(repo, "ls-tree", "-r", "--name-only", "main").splitlines())


def test_off_by_default_lands_as_before(engine, repo):
    assert engine.config.get("gate.integration_commands") == [] and not engine.integrator.enabled()
    p = plan_of(engine)
    t = engine.create_task(p.id, "A", "build", A)
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    assert not int_ops(engine)
    order = [e["new_state"] for e in engine.store.merge_op_events(task_op(engine, t.id)["id"])
             if e["type"] == "merge_step" and e["new_state"]]
    assert "AWAITING_INTEGRATION" not in order


def test_single_task_lands_through_an_integration_candidate(engine, repo, tmp_path):
    runs = not_both(engine, tmp_path)
    p = plan_of(engine)
    t = engine.create_task(p.id, "A", "build", A)
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE and "a.txt" in main_files(repo)
    (iop,) = int_ops(engine)
    assert iop["state"] == "COMPLETED" and iop["landed_sha"] == iop["candidate_sha"]
    assert engine.git.is_ancestor(iop["candidate_sha"], "main") and runs.read_text() == "1"
    order = [e["new_state"] for e in engine.store.merge_op_events(iop["id"]) if e["type"] == "merge_step"
             and e["new_state"]]
    assert order == ["QUEUED", "BUILDING", "VALIDATING", "ROLLBACK_POINT_CREATED", "LANDING", "LANDED", "COMPLETED"]
    top = task_op(engine, t.id)
    torder = [e["new_state"] for e in engine.store.merge_op_events(top["id"]) if e["type"] == "merge_step"
              and e["new_state"]]
    assert torder[-3:] == ["AWAITING_INTEGRATION", "LANDED", "COMPLETED"]
    assert engine.store.get_setting(VERIFIED) == iop["candidate_sha"]
    assert not engine.git.ref_exists(f"refs/heads/workgang/int/{iop['id']}")    # passing: branch deleted
    assert git(repo, "rev-parse", f"workgang/pre-{t.id}") == iop["expected_old"]
    assert git(repo, "status", "--porcelain") == ""


def test_two_branches_that_fail_together_do_not_land(engine, repo, tmp_path):
    """Each branch passes its own gate; together they fail the integration check. Main never holds both, the batch
    is split without blame, the first lands alone and the second goes back for repair with the batch note."""
    not_both(engine, tmp_path)
    engine.config.data["gate"]["integration_batch_max"] = 2
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build", A)
    b = engine.create_task(p.id, "B", "build", B)
    start = git(repo, "rev-parse", "main")
    run(queued_together(engine, a.id, b.id))

    batch = int_ops(engine)[0]
    assert batch["state"] == "FAILED_CHECKS" and batch["expected_old"] == start
    assert [r["task_id"] for r in engine.store.op_tasks(batch["id"])] == [a.id, b.id]
    assert not engine.git.is_ancestor(batch["candidate_sha"], "main")
    assert engine.git.ref_exists(f"refs/heads/workgang/int/{batch['id']}")        # failed: kept
    assert (repo / ".workgang" / "evidence" / "integration" / batch["id"] / "candidate.json").exists()
    files = main_files(repo)
    assert "a.txt" in files and "b.txt" not in files
    assert "add b" not in git(repo, "log", "--format=%s", "main").splitlines()
    assert engine.store.task(a.id).status == Status.DONE
    tb = engine.store.task(b.id)
    assert tb.status in (Status.ERROR, Status.READY) and tb.fix_attempts >= 1
    failed = [e for e in engine.store.events(b.id) if e["type"] == "gate_failed"]
    assert failed and failed[0]["data"]["stage"] == "integration"
    assert f"First seen in batch {batch['id']} with {a.id}" in failed[0]["data"]["output"]
    codes = [e["data"]["code"] for e in engine.store.events(INTEGRATION_ID) if e["type"] == "merge_op"]
    assert "batch_split" in codes and "integration_failed" in codes
    # the first batch cost no fix attempt
    assert engine.store.task(a.id).fix_attempts == 0


def test_batch_failure_in_ask_mode_holds_both_and_asks_once(engine, repo, tmp_path):
    not_both(engine, tmp_path)
    engine.config.data["gate"]["integration_batch_max"] = 2
    engine.config.data["gate"]["integration_on_batch_failure"] = "ask"
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build", A)
    b = engine.create_task(p.id, "B", "build", B)
    start = git(repo, "rev-parse", "main")
    run(queued_together(engine, a.id, b.id))
    assert git(repo, "rev-parse", "main") == start
    for t in (a, b):
        assert engine.store.task(t.id).status == Status.MERGING
        op = engine.store.open_merge_op(t.id)
        assert op["state"] == "AWAITING_INTEGRATION" and op["held"] == 1
        assert engine.schedule_reason(t.id)["rule"] == "needs_human"
    items = [i for i in engine.store.inbox() if i.payload.get("kind") == "integration_batch"]
    # the batch is in queue order, which is whichever session finished first (both run at once)
    order = items[0].payload["tasks"]
    assert len(items) == 1 and sorted(order) == sorted([a.id, b.id])
    first, second = order
    second_file = {a.id: "a.txt", b.id: "b.txt"}[second]

    async def decide():
        await engine.respond(items[0].id, {"action": "split"})
        await engine.wait_idle()

    run(decide())   # split: retried alone in the same order, so the first lands and the second can't join it
    assert engine.store.task(first).status == Status.DONE and second_file not in main_files(repo)


def test_task_gate_and_integration_gate_are_separate_evidence(engine, repo, tmp_path):
    engine.config.data["gate"]["integration_commands"] = [f'"{sys.executable}" -c "print(2)"']
    engine.config.data["gate"]["integration_batch_max"] = 2
    p = plan_of(engine)
    check = {"acceptance": [{"id": "own", "command": f'"{sys.executable}" -c "print(1)"'}]}
    a = engine.create_task(p.id, "A", "build", A, **check)
    b = engine.create_task(p.id, "B", "build", B, **check)
    run(queued_together(engine, a.id, b.id))
    (iop,) = int_ops(engine)
    assert iop["state"] == "COMPLETED"
    rows = engine.store.op_tasks(iop["id"])
    second = rows[1]
    assert second["tip_sha"] != second["validated_sha"]           # a cherry-pick: a new SHA
    assert second["patch_id"] and second["patch_id"] == second["task_patch_id"]
    for r in rows:
        ev = engine.store.evidence(r["task_id"])
        own = [x for x in ev if x["stage"] == "task"]
        integ = [x for x in ev if x["stage"] == "integration"]
        assert own and integ and own[0]["check_id"] == "own" and integ[0]["check_id"] == "integration:0"
        assert own[0]["sha"] == r["validated_sha"] and integ[0]["sha"] == iop["candidate_sha"]
        assert integ[0]["op_id"] == iop["id"] and own[0]["op_id"] == r["task_op_id"]
        assert all(c["state"] == "passed" for c in engine.acceptance_status(r["task_id"]))
        landed = [e for e in engine.store.merge_op_events(r["task_op_id"]) if e["new_state"] == "LANDED"][0]
        assert landed["data"]["evidence_applies"] is True
    # rollback points: the first task's at the candidate's base, the second's at the first task's tip
    assert git(repo, "rev-parse", f"workgang/pre-{rows[0]['task_id']}") == iop["expected_old"]
    assert git(repo, "rev-parse", f"workgang/pre-{rows[1]['task_id']}") == rows[0]["tip_sha"]


def test_red_main_pauses_the_queue_and_returns_no_task(engine, repo, tmp_path):
    engine.config.data["gate"]["integration_commands"] = [f'"{sys.executable}" -c "import sys; sys.exit(3)"']
    p = plan_of(engine)
    t = engine.create_task(p.id, "A", "build", A)
    start = git(repo, "rev-parse", "main")
    run(engine.wait_idle())
    assert git(repo, "rev-parse", "main") == start
    task = engine.store.task(t.id)
    assert task.status == Status.MERGING and task.fix_attempts == 0
    assert engine.store.open_merge_op(t.id)["state"] == "AWAITING_INTEGRATION"
    assert engine.store.get_setting(RED_MAIN) == start and engine.integrator.paused()
    (red,) = [i for i in engine.store.inbox() if i.payload.get("kind") == "integration_main_red"]
    assert red.type == InboxType.ERROR
    codes = [e["data"]["code"] for e in engine.store.events(INTEGRATION_ID) if e["type"] == "merge_op"]
    assert "baseline_run" in codes
    (iop,) = int_ops(engine)
    assert iop["state"] == "FAILED_CHECKS"


def test_workgang_only_move_is_absorbed_and_other_moves_rebuild(engine, repo, tmp_path):
    for path, absorbed in ((".workgang/note.md", True), ("other.txt", False)):
        runs = tmp_path / f"runs-{absorbed}"
        cmd = _script(tmp_path, f"move-{absorbed}.py",
                      "import pathlib, subprocess\n"
                      f"r = pathlib.Path({str(runs)!r})\n"
                      "n = int(r.read_text()) + 1 if r.exists() else 1\n"
                      "r.write_text(str(n))\n"
                      "if n == 1:\n"
                      f"    f = pathlib.Path({str(repo)!r}) / {path!r}\n"
                      "    f.write_text('moved\\n')\n"
                      f"    subprocess.run(['git', 'add', {path!r}], cwd={str(repo)!r}, check=True)\n"
                      f"    subprocess.run(['git', 'commit', '-m', 'outside {absorbed}'], cwd={str(repo)!r}, check=True)\n")
        engine.config.data["gate"]["integration_commands"] = [cmd]
        p = plan_of(engine)
        t = engine.create_task(p.id, f"T{absorbed}", "build",
                               f"fake: write src/{absorbed}.txt x\nfake: commit add {absorbed}")
        run(engine.wait_idle())
        assert engine.store.task(t.id).status == Status.DONE
        iop = int_ops(engine)[-1]
        codes = [e["data"].get("code") for e in engine.store.merge_op_events(iop["id"])]
        if absorbed:
            assert runs.read_text() == "1" and "absorbed" in codes and "main_moved" not in codes
        else:
            assert runs.read_text() == "2" and "main_moved" in codes
        assert engine.git.is_ancestor(iop["candidate_sha"], "main")


def test_cancel_of_a_queued_task_leaves_the_queue(engine, repo, tmp_path):
    not_both(engine, tmp_path)
    p = plan_of(engine)
    t = engine.create_task(p.id, "A", "build", A)

    async def go():
        async with engine.integration_lock:
            for _ in range(400):
                await engine.tick()
                op = engine.store.open_merge_op(t.id)
                if op is not None and op["state"] == "AWAITING_INTEGRATION":
                    break
                await asyncio.sleep(0.05)
            await engine.task_action(t.id, "cancel")
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.CANCELLED
    assert not int_ops(engine) and "a.txt" not in main_files(repo)


def _failed_op(engine, repo, age_days, tasks=()):
    op = engine.store.insert_merge_op(INTEGRATION_ID, "integration", "QUEUED", actor="system", reason="test")
    for i, tid in enumerate(tasks):
        engine.store.add_op_task(op["id"], tid, i)
    branch = f"workgang/int/{op['id']}"
    git(repo, "branch", branch, "main")
    engine.store.update_merge_op(op["id"], actor="system", reason="test", phase="observed", state="FAILED_CHECKS",
                                 finished=True, candidate_branch=branch)
    with engine.store.transaction():
        engine.store.db.execute("UPDATE merge_ops SET finished_at=?, created_at=? WHERE id=?",
                                (time.time() - age_days * 86400, time.time() - age_days * 86400, op["id"]))
    d = engine.integrator.log_dir(op["id"])
    d.mkdir(parents=True, exist_ok=True)
    (d / "0-check.log").write_text("x")
    return op["id"]


def test_retention_keeps_newest_unfinished_and_open(engine, repo):
    engine.config.data["gate"]["integration_keep_failed"] = 3   # young + the two "newest"
    p = plan_of(engine)
    unfinished = engine.create_task(p.id, "Still open", "build")
    old_done = _failed_op(engine, repo, 30, ["T998"])
    old_open = _failed_op(engine, repo, 29, [unfinished.id])
    newest = [_failed_op(engine, repo, 20 - i) for i in range(2)]
    young = _failed_op(engine, repo, 1)
    still = engine.store.insert_merge_op(INTEGRATION_ID, "integration", "QUEUED", actor="system", reason="open")
    git(repo, "branch", f"workgang/int/{still['id']}", "main")
    pruned = engine.integrator.prune()
    assert pruned == [old_done]
    assert not engine.git.ref_exists(f"refs/heads/workgang/int/{old_done}")
    assert not engine.integrator.log_dir(old_done).exists()
    for kept in [old_open, young, *newest]:
        assert engine.git.ref_exists(f"refs/heads/workgang/int/{kept}")
    ev = [e for e in engine.store.events(INTEGRATION_ID) if e["type"] == "reconcile"]
    assert ev and ev[-1]["data"]["code"] == "candidate_pruned" and ev[-1]["op_id"] == old_done
    # `workgang integration prune --all` removes every failed candidate, never an open op
    cli.main(["integration", "prune", "--all", "--repo", str(repo)])
    for gone in [old_open, young, *newest]:
        assert not engine.git.ref_exists(f"refs/heads/workgang/int/{gone}")
    assert engine.git.ref_exists(f"refs/heads/workgang/int/{still['id']}")


def test_prune_orphans_spares_the_integration_worktree(engine, repo, tmp_path):
    engine.git.integration_checkout(git(repo, "rev-parse", "main"))
    assert engine.git.prune_orphans(set()) == []
    assert (engine.git.integration_path() / ".git").exists()


def test_pr_mode_runs_integration_locally_before_the_push(engine, repo, tmp_path):
    from test_recovery import FakeGitHub
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-u", "origin", "main")
    engine.config.data["git"]["land"] = "pr"
    engine.github = FakeGitHub()
    engine.config.data["gate"]["integration_commands"] = [f'"{sys.executable}" -c "import sys; sys.exit(4)"']
    p = plan_of(engine)
    t = engine.create_task(p.id, "A", "build", A)
    run(engine.wait_idle())
    assert engine.github.prs == {}                     # never pushed for review
    failed = [e for e in engine.store.events(t.id) if e["type"] == "gate_failed"]
    assert failed and failed[0]["data"]["stage"] == "integration"
    rows = [r for r in engine.store.evidence(t.id) if r["stage"] == "integration"]
    assert rows and rows[0]["status"] == "failed" and not int_ops(engine)


def test_integration_config_defaults(engine):
    g = engine.config.get("gate")
    assert g["integration_commands"] == [] and g["integration_batch_max"] == 1
    assert g["integration_timeout_s"] == 3600 and g["integration_on_batch_failure"] == "split"
    assert g["integration_keep_days"] == 14 and g["integration_keep_failed"] == 10
    assert json.dumps(g)


# ==== T94: deterministic candidates, constituent SHAs, blame only from evidence ===============
def test_the_same_commits_on_the_same_main_give_the_same_candidate(engine, repo):
    g = engine.git
    base = git(repo, "rev-parse", "main")
    git(repo, "switch", "-q", "-c", "side")
    (repo / "s.txt").write_text("s\n", newline="\n")
    git(repo, "add", "s.txt")
    git(repo, "commit", "-q", "-m", "side")
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    (repo / "m.txt").write_text("m\n", newline="\n")
    git(repo, "add", "m.txt")
    git(repo, "commit", "-q", "-m", "main moved")
    onto = git(repo, "rev-parse", "HEAD")
    shas = []
    for i in range(2):
        wt = repo.parent / f"pick{i}"
        git(repo, "worktree", "add", "-q", "--detach", str(wt), onto)
        time.sleep(1.1)   # a different wall-clock second: the committer date must not come from the clock
        assert g.cherry_pick(wt, base, tip, deterministic=True).ok
        shas.append(git(wt, "rev-parse", "HEAD"))
    assert shas[0] == shas[1]


def test_candidate_records_each_constituent_and_a_batch_failure_blames_no_one(engine, repo, tmp_path):
    not_both(engine, tmp_path)
    engine.config.data["gate"]["integration_batch_max"] = 2
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build", A)
    b = engine.create_task(p.id, "B", "build", B)
    run(queued_together(engine, a.id, b.id))

    batch = int_ops(engine)[0]
    rows = engine.store.op_tasks(batch["id"])
    ev = [e for e in engine.store.merge_op_events(batch["id"]) if e["type"] == "merge_op"]
    built = next(e for e in ev if e["data"].get("code") == "candidate_built")
    parts = built["data"]["constituents"]
    assert [c["task"] for c in parts] == [a.id, b.id]
    for c, r in zip(parts, rows):
        assert c["validated"] == r["validated_sha"] and c["onto"] == r["onto_sha"] and c["tip"] == r["tip_sha"]
    assert parts[-1]["tip"] == batch["candidate_sha"]
    validating = [e for e in engine.store.merge_op_events(batch["id"])
                  if e["type"] == "merge_step" and e["data"].get("step") == "VALIDATING"]
    assert validating and validating[0]["data"]["constituents"] == parts
    split = next(e for e in ev if e["data"].get("code") == "batch_split")
    assert split["data"]["blame"] is None and split["data"]["branch"] == batch["candidate_branch"]

    # B is blamed only by its own run: alone, on a verified main, and the text says so
    single = [o for o in int_ops(engine) if o["id"] != batch["id"] and
              [r["task_id"] for r in engine.store.op_tasks(o["id"])] == [b.id] and o["state"] == "FAILED_CHECKS"]
    assert single
    failed = next(e for e in engine.store.merge_op_events(single[0]["id"])
                  if e["type"] == "merge_op" and e["data"].get("code") == "integration_failed")
    blame = failed["data"]["blame"]
    assert blame["task"] == b.id and blame["basis"] == "alone" and f"batch {batch['id']}" in blame["evidence"]
    out = [e for e in engine.store.events(b.id) if e["type"] == "gate_failed"][0]["data"]["output"]
    assert "Why this task:" in out and "on its own" in out
    assert engine.git.ref_exists(f"refs/heads/{single[0]['candidate_branch']}")     # kept for inspection


def test_ask_mode_item_links_the_kept_candidate_and_blames_no_one(engine, repo, tmp_path):
    not_both(engine, tmp_path)
    engine.config.data["gate"]["integration_batch_max"] = 2
    engine.config.data["gate"]["integration_on_batch_failure"] = "ask"
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build", A)
    b = engine.create_task(p.id, "B", "build", B)
    run(queued_together(engine, a.id, b.id))
    (item,) = [i for i in engine.store.inbox() if i.payload.get("kind") == "integration_batch"]
    batch = int_ops(engine)[0]
    assert item.payload["blame"] is None
    assert item.payload["branch"] == batch["candidate_branch"]
    assert engine.git.ref_exists(f"refs/heads/{item.payload['branch']}")
    assert (repo / item.payload["log_dir"] / "candidate.json").exists()
    assert "No task is blamed" in item.payload["reason"] and item.payload["branch"] in item.payload["reason"]
