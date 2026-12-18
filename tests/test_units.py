from pathlib import Path

import pytest

from workgang import dag, permissions, specs
from workgang.models import Kind, Status, Task, TransitionError, check_transition


def T(id, deps=(), status=Status.BLOCKED, est=1.0):
    return Task(id=id, plan_id="P1", title=id, kind=Kind.BUILD, status=status, depends_on=list(deps), estimate=est)


def test_transitions():
    check_transition(Status.BLOCKED, Status.READY)
    with pytest.raises(TransitionError):
        check_transition(Status.DONE, Status.RUNNING)


def test_cycle_detection():
    dag.validate([T("a"), T("b", ["a"])])
    with pytest.raises(dag.CycleError):
        dag.validate([T("a", ["b"]), T("b", ["a"])])
    with pytest.raises(ValueError):
        dag.validate([T("a", ["zzz"])])


def test_critical_path_and_progress():
    ts = [T("a", est=2), T("b", ["a"]), T("c", ["b"], est=3), T("d")]
    cp = dag.critical_path_lengths(ts)
    assert cp["a"] == 6 and cp["d"] == 1
    ts[0].status = Status.DONE
    pr = dag.progress(ts)
    assert pr["done"] == 2 and pr["total"] == 7


def test_permissions(tmp_path):
    allow = ["Read", "Edit", "Bash(git add*)", "Bash(pytest*)", "Write(.workgang/*)"]
    assert permissions.check("Bash", {"command": "git add -A"}, allow, tmp_path)[0]
    assert permissions.check("Bash", {"command": "git add . && pytest -q"}, allow, tmp_path)[0]
    assert not permissions.check("Bash", {"command": "git add . && rm -rf /"}, allow, tmp_path)[0]
    assert not permissions.check("Bash", {"command": "git add $(rm -rf x)"}, allow, tmp_path)[0]
    assert permissions.check("Edit", {"file_path": str(tmp_path / "x.py")}, allow, tmp_path)[0]
    assert not permissions.check("Edit", {"file_path": str(tmp_path.parent / "x.py")}, allow, tmp_path)[0]
    assert permissions.check("Write", {"file_path": ".workgang/reviews/T1.md"}, allow, tmp_path)[0]
    assert not permissions.check("Write", {"file_path": "src/a.py"}, allow, tmp_path)[0]
    assert permissions.suggest_pattern("Bash", {"command": "npm install left-pad"}) == "Bash(npm install*)"


def test_specs_roundtrip(tmp_path: Path):
    t = Task(id="T3", plan_id="P1", title="Do it", kind=Kind.GRILL, body="Body\n\n- [ ] crit",
             depends_on=["T1"], estimate=2, outcome="All good")
    specs.write_task(tmp_path, t)
    _, _, tasks = specs.load_all(tmp_path)
    (r,) = tasks
    assert (r.id, r.kind, r.depends_on, r.estimate, r.outcome) == ("T3", Kind.GRILL, ["T1"], 2.0, "All good")
    assert r.body == "Body\n\n- [ ] crit"


# ==== sizing and uncertainty metadata (T24) ====================================================
def test_normalise_sizing():
    from workgang.models import normalise_sizing
    assert normalise_sizing(None) == {} and normalise_sizing({"title": "x"}) == {}
    flat = {"size": "L", "uncertainty": " High", "risk": "", "expected_files": ["./src/a.py", "src/b/"], "x": 1}
    assert normalise_sizing(flat) == {"size": "l", "uncertainty": "high",
                                      "expected_files": ["src/a.py", "src/b/**"]}
    assert normalise_sizing({"sizing": {"risk": "low"}}) == {"risk": "low"}
    for bad in ({"size": "huge"}, {"risk": "extreme"}, {"sizing": {"colour": "red"}}, {"expected_files": 3}, "m"):
        with pytest.raises(ValueError):
            normalise_sizing(bad)


def test_sizing_and_actuals_round_trip_through_task_files(tmp_path: Path):
    t = Task(id="T3", plan_id="P1", title="Do it", kind=Kind.BUILD, estimate=1.5,
             sizing={"size": "s", "uncertainty": "medium", "risk": "high", "expected_files": ["src/a.py"]},
             actuals={"duration_s": 12.5, "cost_usd": 0.25, "files_changed": 3})
    path = specs.write_task(tmp_path, t)
    meta, _ = specs.parse(path.read_text())
    keys = list(meta)
    assert keys.index("estimate") < keys.index("size") < keys.index("actual")
    assert meta["actual"] == {"duration_s": 12.5, "cost_usd": 0.25, "files_changed": 3}
    (r,) = specs.load_all(tmp_path)[2]
    assert r.sizing == t.sizing and r.actuals == t.actuals
    # unset sizing writes nothing; a bad value names the file
    bare = Task(id="T4", plan_id="P1", title="Bare", kind=Kind.BUILD)
    assert "size" not in specs.parse(specs.write_task(tmp_path, bare).read_text())[0]
    p = specs.task_path(tmp_path, "P1", "T4")
    p.write_text(p.read_text().replace("kind: build", "kind: build\nsize: huge"))
    with pytest.raises(ValueError, match="T4.md: size must be one of"):
        specs.load_all(tmp_path)


def test_sizing_through_the_engine_and_proposals(engine, repo):
    g = engine.create_goal("G", auto_plan=False)
    p = engine.create_plan(g.id, "Plan", with_planner=False)
    t = engine.create_task(p.id, "Sized", "build", "fake: sleep 0", sizing={"size": "m", "risk": "low"})
    assert engine.store.task(t.id).sizing == {"size": "m", "risk": "low"}
    assert "size: m" in specs.task_path(repo, p.id, t.id).read_text()
    e = engine.edit_task(t.id, sizing={"uncertainty": "high"})
    assert e.sizing == {"uncertainty": "high"} and e.to_dict()["sizing"] == {"uncertainty": "high"}
    with pytest.raises(ValueError):
        engine.edit_task(t.id, sizing={"size": "enormous"})
    engine.sync_from_files()
    assert engine.store.task(t.id).sizing == {"uncertainty": "high"}
    planner = engine.store.task(t.id)
    drafts = engine._materialise_proposal(planner, [
        {"key": "a", "title": "A", "kind": "build", "size": "xl", "uncertainty": "high",
         "expected_files": ["src/x.py"], "lint_allow": "size.large: atomic"}], dry_run=True)
    assert drafts[0].sizing == {"size": "xl", "uncertainty": "high", "expected_files": ["src/x.py"]}
    assert "Lint allow: size.large: atomic" in drafts[0].body
    with pytest.raises(ValueError):
        engine._materialise_proposal(planner, [{"key": "a", "title": "A", "kind": "build", "risk": "?"}],
                                     dry_run=True)


def test_actuals_are_recorded_for_a_finished_fake_task(engine, repo):
    from conftest import run
    g = engine.create_goal("G", auto_plan=False)
    p = engine.create_plan(g.id, "Plan", with_planner=False)
    t = engine.create_task(p.id, "Write two files", "build",
                           "fake: cost 0.3\nfake: write src/a.txt a\nfake: write src/b.txt b\nfake: commit two",
                           estimate=1.5, sizing={"size": "s"})
    run(engine.wait_idle())
    done = engine.store.task(t.id)
    assert done.status == Status.DONE
    act = done.actuals
    assert act["cost_usd"] == pytest.approx(done.cost_usd) and act["cost_usd"] > 0
    assert act["duration_s"] >= 0
    assert act["files_changed"] >= 2            # src/a.txt, src/b.txt (and the fake runner's own file)
    meta, _ = specs.parse(specs.task_path(repo, p.id, t.id).read_text())
    assert meta["estimate"] == 1.5 and meta["size"] == "s" and meta["actual"] == act
    assert done.to_dict()["actuals"] == act
