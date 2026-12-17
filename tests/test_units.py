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
