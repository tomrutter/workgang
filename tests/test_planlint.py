"""Plan lint (T21): one test per rule, the CLI, and this repository's own plan G1."""
import json
from pathlib import Path

import pytest

from workgang import cli, dag, planlint
from workgang.models import Kind, Plan, Status, Task

ROOT = Path(__file__).resolve().parents[1]
CHECK = [{"id": "tests", "description": "", "kind": "command", "command": "pytest -q", "required": True}]


def T(tid, kind="build", deps=(), scope=("src/a/**",), acceptance=CHECK, body="", estimate=1.0,
      status=Status.DRAFT, plan="P1"):
    return Task(id=tid, plan_id=plan, title=tid, kind=Kind(kind), status=status, body=body, depends_on=list(deps),
                estimate=estimate, scope=list(scope), acceptance=[dict(c) for c in acceptance])


def rules(findings, severity=None):
    return sorted((f.rule, f.task) for f in findings if severity is None or f.severity == severity)


def test_clean_plan_has_no_findings():
    tasks = [T("T1", scope=["src/a/**"]), T("T2", deps=["T1"], scope=["src/a/**"]), T("T3", scope=["docs/**"])]
    assert planlint.lint(tasks) == []
    assert planlint.report([]) == {"ok": True, "errors": 0, "warnings": 0, "findings": []}


def test_unknown_dependency_is_an_error_but_known_context_resolves_it():
    found = planlint.lint([T("T2", deps=["T9"])])
    assert rules(found) == [("deps.unknown", "T2")] and found[0].severity == "error"
    assert found[0].related == ("T9",)
    assert planlint.lint([T("T2", deps=["T1"])], context=[T("T1", status=Status.DONE)]) == []


def test_cycles_are_errors_via_dag_validate():
    found = planlint.lint([T("T1", deps=["T2"], scope=["a/**"]), T("T2", deps=["T1"], scope=["b/**"])])
    assert [f.rule for f in found] == ["deps.cycle"]
    assert set(found[0].related) == {"T1", "T2"} and found[0].severity == "error"
    assert [f.rule for f in planlint.lint([T("T1", deps=["T1"])])] == ["deps.cycle"]


def test_build_task_needs_acceptance_criteria():
    assert rules(planlint.lint([T("T1", acceptance=[])]), "error") == [("acceptance.missing", "T1")]
    prose = planlint.lint([T("T1", acceptance=[], body="Do it.\n\nAcceptance criteria:\n- works")])
    assert rules(prose) == [("acceptance.prose", "T1")] and prose[0].severity == "warning"
    assert rules(planlint.lint([T("T1", acceptance=[], body="## Acceptance\n\n- works")])) == [
        ("acceptance.prose", "T1")]
    human = [{"id": "look", "description": "a person looks", "kind": "human", "command": "", "required": True}]
    assert rules(planlint.lint([T("T1", acceptance=human)])) == [("acceptance.command", "T1")]
    # other kinds need none
    assert planlint.lint([T("T1", kind="review", acceptance=[], scope=[])]) == []


def test_build_task_needs_a_scope_or_a_scope_reason():
    assert rules(planlint.lint([T("T1", scope=[])]), "error") == [("scope.missing", "T1")]
    assert planlint.lint([T("T1", scope=[], body="Scope reason: renames a symbol everywhere")]) == []
    assert planlint.lint([T("T1", scope=[], body="- **Scope reason:** cross-cutting")]) == []
    # the plan's default scope counts
    assert planlint.lint([T("T1", scope=[])], plan_scopes={"P1": ["packages/api/**"]}) == []


def test_overlapping_scopes_of_concurrent_tasks_warn():
    a, b = T("T1", scope=["src/api/**"]), T("T2", scope=["src/api/routes.py"])
    found = planlint.lint([a, b])
    assert rules(found) == [("scope.overlap", "T1")] and found[0].severity == "warning"
    assert found[0].related == ("T2",)
    # a dependency (even transitive) orders them, so no warning
    chain = [a, T("T3", deps=["T1"], scope=["x/**"]), T("T2", deps=["T3"], scope=["src/api/routes.py"])]
    assert planlint.lint(chain) == []
    # finished context tasks never run at the same time as anything
    assert planlint.lint([a], context=[T("T2", scope=["src/api/**"], status=Status.DONE)]) == []
    # an approved, unfinished task does
    found = planlint.lint([a], context=[T("T9", scope=["src/api/**"], status=Status.READY)])
    assert rules(found) == [("scope.overlap", "T1")]
    # context-only pairs are not reported
    assert planlint.lint([T("T5", scope=["docs/**"])], context=[a, b]) == []


def test_external_tasks_name_a_completion_signal_and_an_owner():
    found = planlint.lint([T("T1", kind="external", scope=[], acceptance=[], body="Wait for the vendor.")])
    assert rules(found, "error") == [("external.signal", "T1")]
    assert rules(found, "warning") == [("external.owner", "T1")]
    ok = T("T1", kind="external", scope=[], acceptance=[], body="Wait.\n\nOwner: Tom\nDone when: the key arrives")
    assert planlint.lint([ok]) == []


def test_large_estimates_and_broad_scopes_warn():
    found = planlint.lint([T("T1", estimate=4)])
    assert rules(found) == [("size.estimate", "T1")] and found[0].severity == "warning"
    assert rules(planlint.lint([T("T1", scope=["**/*.py"])])) == [("size.scope", "T1")]
    many = [f"pkg/m{i}/**" for i in range(10)]
    assert rules(planlint.lint([T("T1", scope=many)])) == [("size.scope", "T1")]
    lax = planlint.Limits(max_estimate=5, max_scope_patterns=20)
    assert planlint.lint([T("T1", estimate=4, scope=many)], limits=lax) == []
    assert planlint.Limits.from_config(lambda k, d: {"lint.max_estimate": 3}.get(k, d)).max_estimate == 3


def test_errors_sort_first_and_render():
    found = planlint.lint([T("T1", estimate=9), T("T2", scope=[], deps=["T1"])])
    assert [f.severity for f in found] == ["error", "warning"]
    text = planlint.render(found)
    assert "scope.missing" in text and text.endswith("1 error(s), 1 warning(s)")
    assert set(planlint.RULES) >= {f.rule for f in found}


def test_body_fields_round_trip_into_the_body():
    body = planlint.with_body_fields("Do it.", {"scope_reason": "everywhere", "owner": "Tom", "done_when": "x"})
    assert body.endswith("Scope reason: everywhere\nOwner: Tom\nDone when: x")
    assert planlint.body_field(body, "owner") == "Tom"
    assert planlint.with_body_fields(body, {"owner": "Ann"}) == body   # already there
    assert planlint.with_body_fields("Do it.", {}) == "Do it."


def test_ancestors():
    tasks = [T("A"), T("B", deps=["A"]), T("C", deps=["B", "X"])]
    assert dag.ancestors(tasks) == {"A": frozenset(), "B": {"A"}, "C": {"A", "B"}}


def test_for_target_selects_plans_goals_and_tasks():
    plans = [Plan("P1", "G1", "one"), Plan("P2", "G1", "two"), Plan("P3", "G2", "three")]
    tasks = [T("T1", scope=[], plan="P1"), T("T2", scope=[], plan="P2"), T("T3", scope=[], plan="P3"),
             T("T4", scope=[], plan="P3", status=Status.DONE)]
    def subj(target):
        return sorted(f.task for f in planlint.for_target(tasks, target, plans))
    assert subj("") == ["T1", "T2", "T3"]           # finished work is history
    assert subj("G1") == ["T1", "T2"]
    assert subj("P3") == ["T3"]
    assert subj("T2") == ["T2"]
    with pytest.raises(KeyError):
        planlint.for_target(tasks, "nope", plans)


def test_cli_lint_exit_codes(engine, capsys):
    p = engine.create_plan(engine.create_goal("G", auto_plan=False).id, "Plan", with_planner=False)
    engine.create_task(p.id, "Good", "build", "Acceptance criteria:\n- ok", scope=["src/**"])
    cli.main(["lint", p.id, "--repo", str(engine.repo)])
    assert "0 error(s), 1 warning(s)" in capsys.readouterr().out
    bad = engine.create_task(p.id, "Bad", "build")
    with pytest.raises(SystemExit) as e:
        cli.main(["lint", p.id, "--repo", str(engine.repo), "--json"])
    assert e.value.code == 1
    rep = json.loads(capsys.readouterr().out)
    assert rep["ok"] is False and {(f["rule"], f["task"]) for f in rep["findings"]} >= {
        ("acceptance.missing", bad.id), ("scope.missing", bad.id)}
    with pytest.raises(SystemExit) as e:
        cli.main(["lint", "P99", "--repo", str(engine.repo)])
    assert "no plan, goal or task" in str(e.value.code)


@pytest.mark.skipif(not (ROOT / ".workgang" / "plans").is_dir(), reason="needs the repository's own plans")
def test_this_repositorys_plan_g1_has_no_lint_errors(capsys):
    cli.main(["lint", "G1", "--repo", str(ROOT), "--errors-only"])   # exits 1 on errors
    assert capsys.readouterr().out.strip().startswith("0 error(s)")
