"""Release tests for 0.3, workflow correctness (the external review's section 7; task T57).

One named test per release gate, all on the fake backend:

- a task cannot start before all its required dependencies are complete;
- a cyclic plan is rejected;
- a task with an unresolved mandatory human decision cannot merge;
- a task with a failed required acceptance check cannot merge;
- a changed commit invalidates prior test evidence;
- a rejected task cannot be silently rescheduled.

Each test drives the engine the way a user would (the inbox, task actions, a restart) and checks the outcome on
main, in the database and in the event log, not only the task's status."""
from __future__ import annotations

import json

import pytest
from conftest import git, run

from workgang import dag, planlint, specs
from workgang.models import InboxType, Kind, Status, Task

from .conftest import ever_ran, py, status_events

FEATURE = "fake: write src/f.txt feature\nfake: commit add f"


def _main(repo) -> str:
    return git(repo, "rev-parse", "main")


def _on_main(engine, repo, path: str) -> bool:
    return bool(git(repo, "ls-tree", "--name-only", "main", path))


def _first_status_event(engine, task_id: str, to: str) -> int:
    return next(e["id"] for e in status_events(engine, task_id) if e["data"]["to"] == to)


# ---- 1. dependencies ---------------------------------------------------------------------------------------------
def test_a_task_cannot_start_before_all_its_required_dependencies_are_complete(engine, repo, plan, restart):
    a = engine.create_task(plan, "Done first", "build", "fake: write src/a.txt a\nfake: commit add a")
    b = engine.create_task(plan, "Decide", "grill", "fake: ask Which storage?")
    c = engine.create_task(plan, "Needs both", "build", "fake: write src/c.txt c\nfake: commit add c",
                           depends_on=[a.id, b.id])
    f = engine.create_task(plan, "Breaks", "build", "fake: fail broken on purpose")
    g = engine.create_task(plan, "After the broken one", "build", depends_on=[f.id])

    run(engine.wait_idle())
    assert engine.store.task(a.id).status == Status.DONE
    assert engine.store.task(b.id).status == Status.NEEDS_INPUT          # one dependency done, one not
    assert engine.store.task(f.id).status == Status.ERROR
    for blocked, waiting_on in ((c, b), (g, f)):
        t = engine.store.task(blocked.id)
        assert t.status == Status.BLOCKED and not ever_ran(engine, blocked.id)
        assert t.session_id is None and not engine.git.worktree_exists(blocked.id)
        assert blocked.id not in [x.id for x in engine.candidates()]
        assert waiting_on.id in json.dumps(engine.schedule_reason(blocked.id))
    assert not _on_main(engine, repo, "src/c.txt")

    # nudging it (a retry from the CLI or API) or restarting Workgang does not start it either
    async def nudge():
        await engine.task_action(c.id, "retry")
        await engine.wait_idle()

    run(nudge())
    assert engine.store.task(c.id).status == Status.BLOCKED and not ever_ran(engine, c.id)
    e2 = restart(engine)
    run(e2.wait_idle())
    assert e2.store.task(c.id).status == Status.BLOCKED and not ever_ran(e2, c.id)
    assert e2.store.task(g.id).status == Status.BLOCKED and not ever_ran(e2, g.id)

    # the last dependency completes: only now does the task start, and it finishes
    async def answer():
        (item,) = [i for i in e2.store.inbox(task_id=b.id) if i.type == InboxType.QUESTION]
        await e2.respond(item.id, {"answers": {"q1": "SQLite"}})
        await e2.wait_idle()

    run(answer())
    assert e2.store.task(c.id).status == Status.DONE and _on_main(e2, repo, "src/c.txt")
    started = _first_status_event(e2, c.id, "running")
    assert started > _first_status_event(e2, a.id, "done")
    assert started > _first_status_event(e2, b.id, "done")
    assert e2.store.task(g.id).status == Status.BLOCKED and not ever_ran(e2, g.id)   # its dependency still failed


# ---- 2. cycles ---------------------------------------------------------------------------------------------------
def test_a_cyclic_plan_is_rejected(engine, repo, plan):
    # a planner proposing a cycle: the proposal is refused with the reason, and no draft is created
    cyclic = [{"key": "x", "title": "X", "kind": "build", "depends_on": ["y"], "scope": ["src/x/**"],
               "acceptance": [{"id": "t", "command": "true"}]},
              {"key": "y", "title": "Y", "kind": "build", "depends_on": ["x"], "scope": ["src/y/**"],
               "acceptance": [{"id": "t", "command": "true"}]}]
    planner = engine.create_task(plan, "Plan it", "plan", f"fake: propose {json.dumps(cyclic)}\n"
                                 "fake: review .workgang/reviews/plan.md")
    before = {t.id for t in engine.store.tasks()}
    run(engine.wait_idle())
    added = [t for t in engine.store.tasks() if t.id not in before]
    assert added == [] and engine.store.get_setting(f"drafts:{planner.id}", []) == []
    told = [e["data"]["text"] for e in engine.store.events(planner.id) if e["type"] == "tool_result"]
    assert any(x.startswith("Proposal rejected") and "->" in x for x in told), told   # the cycle's path
    (review,) = [i for i in engine.store.inbox(task_id=planner.id) if i.open]
    assert review.payload["drafts"] == []                    # nothing to approve

    # editing a live task into a cycle is refused and changes nothing, in the database or the spec file
    a = engine.create_task(plan, "A", "build", "fake: block not yet")
    b = engine.create_task(plan, "B", "build", depends_on=[a.id])
    spec = specs.task_path(repo, plan, a.id)
    text, head = spec.read_text(encoding="utf-8"), _main(repo)
    with pytest.raises(dag.CycleError):
        engine.edit_task(a.id, depends_on=[b.id])
    with pytest.raises(dag.CycleError):
        engine.edit_task(a.id, depends_on=[a.id])
    assert engine.store.task(a.id).depends_on == [] and spec.read_text(encoding="utf-8") == text
    assert _main(repo) == head

    # hand-written spec files with a cycle: Workgang warns, `workgang lint` reports an error, neither task runs, and
    # no new task can be added until the cycle is fixed (the rest of the plan carries on)
    other = engine.create_task(plan, "Unrelated", "build")
    p_dir = specs.task_path(repo, plan, "T900").parent
    for tid, dep in (("T900", "T901"), ("T901", "T900")):
        specs.write_task(repo, Task(id=tid, plan_id=plan, title=f"Loop {tid}", kind=Kind.BUILD,
                                    depends_on=[dep], scope=["src/loop/**"]))
    assert (p_dir / "T900.md").exists() and (p_dir / "T901.md").exists()
    engine.warnings.clear()
    engine.sync_from_files()
    assert any("cycle" in w.lower() or "->" in w for w in engine.warnings), engine.warnings
    found = planlint.lint([t for t in engine.store.tasks() if t.id in ("T900", "T901")], engine.store.tasks())
    assert any(f.rule == "deps.cycle" and f.severity == "error" for f in found), found
    with pytest.raises(dag.CycleError):
        engine.create_task(plan, "Added while the cycle is there", "build")
    run(engine.wait_idle())
    for tid in ("T900", "T901"):
        assert engine.store.task(tid).status == Status.BLOCKED and not ever_ran(engine, tid)
    assert engine.store.task(other.id).status == Status.DONE   # the cycle stalls only itself, not the scheduler


# ---- 3. human decisions ------------------------------------------------------------------------------------------
def test_a_task_with_an_unresolved_mandatory_human_decision_cannot_merge(engine, repo, plan, restart):
    t = engine.create_task(plan, "Feature", "build", FEATURE,
                           acceptance=[{"id": "tests", "command": py("print('ok')")},
                                       {"id": "sign-off", "kind": "human", "description": "Tom signs it off"}])
    run(engine.wait_idle())
    head = _main(repo)

    def still_held(e):
        task = e.store.task(t.id)
        op = e.store.open_merge_op(t.id)
        assert task.status == Status.MERGING and op is not None and op["state"] == "AWAITING_CHECKS"
        assert _main(repo) == head and not _on_main(e, repo, "src/f.txt")
        assert not engine.git.is_ancestor(op["validated_sha"], "main")
        assert not [x for x in e.store.events(t.id) if x["type"] == "merged"]
        (item,) = [i for i in e.store.inbox(task_id=t.id) if i.open]
        assert item.type == InboxType.CHECK and item.payload["check_id"] == "sign-off"
        assert {s["id"]: s["state"] for s in e.acceptance_status(t.id)} == {"tests": "passed", "sign-off": "none"}
        return item

    item = still_held(engine)

    # an agent relaying through MCP cannot decide it, nor waive it
    async def agent_tries():
        with pytest.raises(ValueError, match="only a person"):
            await engine.respond(item.id, {"verdict": "pass"}, actor="agent")
        with pytest.raises(ValueError, match="only a person"):
            await engine.respond(item.id, {"verdict": "waive", "reason": "looks fine to me"}, actor="agent")
        await engine.wait_idle()

    run(agent_tries())
    item = still_held(engine)

    # a restart does not lose the wait or let the merge through
    e2 = restart(engine)
    run(e2.wait_idle())
    item = still_held(e2)

    # the person decides: only now does it land, and the landed commit is the one the gate tested
    async def person_passes():
        await e2.respond(item.id, {"verdict": "pass", "text": "signed off"})
        await e2.wait_idle()

    run(person_passes())
    assert e2.store.task(t.id).status == Status.DONE and _on_main(e2, repo, "src/f.txt")
    op = e2.store.merge_ops(t.id)[-1]
    assert op["landed_sha"] == op["validated_sha"]
    human = next(r for r in e2.store.evidence(t.id) if r["kind"] == "human")
    assert human["status"] == "passed"
    assert next(x for x in e2.store.events(t.id) if x["type"] == "evidence"
                and x["data"]["kind"] == "human")["actor"] == "user"


# ---- 4. failed required checks -----------------------------------------------------------------------------------
def test_a_task_with_a_failed_required_acceptance_check_cannot_merge(engine, repo, plan, restart, tmp_path):
    flag = tmp_path / "fixed"
    check = py(f"import os, sys; ok = os.path.exists(r'{flag}'); print('ok' if ok else '1 failed'); "
               "sys.exit(0 if ok else 1)")
    t = engine.create_task(plan, "Feature", "build", FEATURE,
                           acceptance=[{"id": "tests", "command": check},
                                       {"id": "lint", "command": py("print('fine')"), "required": False},
                                       {"id": "style", "kind": "review", "description": "advisory only"}])
    head = _main(repo)
    run(engine.wait_idle())

    def refused(e):
        task = e.store.task(t.id)
        assert task.status == Status.ERROR
        assert _main(repo) == head and not _on_main(e, repo, "src/f.txt")
        assert not [x for x in e.store.events(t.id) if x["type"] == "merged"]
        assert f"workgang/pre-{t.id}" not in git(repo, "tag")
        assert all(o["state"] == "FAILED_CHECKS" and not o["landed_sha"] for o in e.store.merge_ops(t.id))
        assert e.acceptance_status(t.id)[0]["state"] == "failed"
        (item,) = [i for i in e.store.inbox(task_id=t.id) if i.open]
        assert item.type == InboxType.ERROR and item.payload["stage"] == "acceptance"
        assert item.payload["checks"] == ["tests"]
        return item

    refused(engine)
    assert engine.store.task(t.id).fix_attempts >= 1       # it went back to the session before giving up

    # a retry with the check still failing, and a restart, do not let it through either
    async def retry(e):
        await e.task_action(t.id, "retry")
        await e.wait_idle()

    run(retry(engine))
    refused(engine)
    e2 = restart(engine)
    run(e2.wait_idle())
    item = refused(e2)

    # once the check passes on the candidate, it lands
    flag.write_text("yes", encoding="utf-8")

    async def fixed():
        await e2.respond(item.id, {"action": "retry"})
        await e2.wait_idle()

    run(fixed())
    assert e2.store.task(t.id).status == Status.DONE and _on_main(e2, repo, "src/f.txt")
    landed = e2.store.merge_ops(t.id)[-1]["landed_sha"]
    passing = [r for r in e2.store.evidence(t.id, check_id="tests") if r["status"] == "passed"]
    assert passing and passing[-1]["sha"] == landed


# ---- 5. evidence is bound to the commit --------------------------------------------------------------------------
@pytest.mark.parametrize("what_moves", ["main", "branch"])
def test_a_changed_commit_invalidates_prior_test_evidence(engine, repo, plan, what_moves):
    """The command check passes on the first candidate, then a commit changes what would land (main moves, or the
    task branch gets a new commit) while a human check holds the merge. The earlier pass no longer counts: the
    check runs again on the new candidate, fails there, and nothing lands."""
    check = py("import os, sys; bad = os.path.exists('BREAK'); print('broken' if bad else 'ok'); sys.exit(int(bad))")
    t = engine.create_task(plan, "Feature", "build", FEATURE,
                           acceptance=[{"id": "tests", "command": check},
                                       {"id": "sign-off", "kind": "human", "description": "Tom signs it off"}])
    run(engine.wait_idle())
    op = engine.store.open_merge_op(t.id)
    assert op["state"] == "AWAITING_CHECKS"
    (first,) = engine.store.evidence(t.id, check_id="tests")
    assert first["status"] == "passed" and first["sha"] == op["validated_sha"]

    if what_moves == "main":
        (repo / "BREAK").write_text("x\n", encoding="utf-8", newline="\n")
        git(repo, "add", "BREAK")
        git(repo, "commit", "-m", "outside commit that breaks the feature")
    else:
        wt = engine.git.worktree_path(t.id)
        (wt / "BREAK").write_text("x\n", encoding="utf-8", newline="\n")
        git(wt, "add", "BREAK")
        git(wt, "commit", "-m", "a later commit on the task branch")
        head = engine.git.worktree_head(t.id)
        assert head != first["sha"]
        st = engine.acceptance_status(t.id)[0]
        assert st["state"] == "stale" and st["evidence_id"] is None and first["id"] in st["stale_ids"]
    main_before = _main(repo)

    async def person_passes():
        (item,) = [i for i in engine.store.inbox(task_id=t.id) if i.type == InboxType.CHECK]
        await engine.respond(item.id, {"verdict": "pass"})
        await engine.wait_idle()

    run(person_passes())
    rows = engine.store.evidence(t.id, check_id="tests")
    assert rows[0] == first                                   # the old row is kept, never rewritten
    later = rows[1:]
    assert later and all(r["sha"] != first["sha"] for r in later)
    assert all(r["status"] == "failed" for r in later)        # re-run on the new candidate, and it failed there
    assert _main(repo) == main_before and not _on_main(engine, repo, "src/f.txt")
    assert not any(o["landed_sha"] for o in engine.store.merge_ops(t.id))
    assert not [x for x in engine.store.events(t.id) if x["type"] == "merged"]
    assert engine.store.task(t.id).status != Status.DONE
    assert engine.acceptance_status(t.id)[0]["state"] != "passed"


# ---- 6. rejection is final until reopened ------------------------------------------------------------------------
def test_a_rejected_task_cannot_be_silently_rescheduled(engine, repo, plan, restart):
    asking = engine.create_task(plan, "Ask first", "grill", "fake: ask Which colour?")
    broken = engine.create_task(plan, "Broken", "build", "fake: fail broken on purpose")
    after = engine.create_task(plan, "After the rejected one", "build", depends_on=[asking.id])
    run(engine.wait_idle())
    assert engine.store.task(asking.id).status == Status.NEEDS_INPUT
    assert engine.store.task(broken.id).status == Status.ERROR
    (question,) = [i for i in engine.store.inbox(task_id=asking.id) if i.open]
    (error,) = [i for i in engine.store.inbox(task_id=broken.id) if i.open]

    async def reject():
        await engine.task_action(asking.id, "reject", "not needed")
        await engine.task_action(broken.id, "reject")
        await engine.wait_idle()

    run(reject())
    runs = {tid: len([e for e in engine.store.events(tid) if e["type"] == "run_start"])
            for tid in (asking.id, broken.id)}

    def still_rejected(e):
        for tid in (asking.id, broken.id):
            task = e.store.task(tid)
            assert task.status == Status.REJECTED, (tid, task.status)
            assert tid not in e.running and tid not in [c.id for c in e.candidates()]
            assert not e.git.worktree_exists(tid) and not e.git.has_branch(tid)
            assert not [i for i in e.store.inbox(task_id=tid) if i.open]
            assert len([x for x in e.store.events(tid) if x["type"] == "run_start"]) == runs[tid]
            assert e.schedule_reason(tid)["rule"] == "finished"
        assert e.store.task(after.id).status == Status.BLOCKED and not ever_ran(e, after.id)

    still_rejected(engine)

    # answering the stale question or the stale error item does not bring it back
    async def stale_answers():
        with pytest.raises(ValueError):
            await engine.respond(question.id, {"answers": {"q1": "Blue"}})
        with pytest.raises(ValueError):
            await engine.respond(error.id, {"action": "retry"})
        for _ in range(3):
            engine.refresh()
            await engine.wait_idle()

    run(stale_answers())
    still_rejected(engine)

    # nor does "retry" or "restart" (CLI, API or an agent's task_action tool): only "reopen" runs it again
    async def retry_restart():
        for action in ("retry", "restart"):
            with pytest.raises(ValueError, match="reopen"):
                await engine.task_action(broken.id, action)
        await engine.wait_idle()

    run(retry_restart())
    still_rejected(engine)

    # nor does editing its spec file by hand and syncing, or restarting Workgang
    spec = specs.task_path(repo, plan, broken.id)
    spec.write_text(spec.read_text(encoding="utf-8").replace("title: Broken", "title: Broken (edited)"),
                    encoding="utf-8", newline="\n")
    engine.sync_from_files()
    assert engine.store.task(broken.id).title == "Broken (edited)"
    run(engine.wait_idle())
    still_rejected(engine)
    e2 = restart(engine)
    run(e2.wait_idle())
    still_rejected(e2)

    # reopening is the explicit way back, and the dependant follows once it is done
    async def reopen():
        await e2.task_action(asking.id, "reopen")
        await e2.wait_idle()
        (item,) = [i for i in e2.store.inbox(task_id=asking.id) if i.open]
        await e2.respond(item.id, {"answers": {"q1": "Green"}})
        await e2.wait_idle()

    run(reopen())
    assert e2.store.task(asking.id).status == Status.DONE
    assert e2.store.task(after.id).status == Status.DONE
    assert e2.store.task(broken.id).status == Status.REJECTED
