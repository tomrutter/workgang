"""Plan lint (T21): one test per rule, the CLI, and this repository's own plan G1."""
import json
from pathlib import Path

import pytest

from workgang import cli, dag, planlint
from workgang.models import Kind, Plan, Status, Task, normalise_sizing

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


# ==== sizing and uncertainty (T24) =============================================================
def S(tid, sizing, **kw):
    t = T(tid, **kw)
    t.sizing = normalise_sizing(sizing)
    return t


def test_large_sizes_warn_and_the_limit_is_configurable():
    assert planlint.lint([S("T1", {"size": "m"})]) == []
    for size in ("l", "xl"):
        found = planlint.lint([S("T1", {"size": size})])
        assert rules(found) == [("size.large", "T1")] and found[0].severity == "warning"
    lax = planlint.Limits.from_config(lambda k, d: {"lint.max_size": "XL"}.get(k, d))
    assert lax.max_size == "xl" and planlint.lint([S("T1", {"size": "xl"})], limits=lax) == []
    assert planlint.Limits.from_config(lambda k, d: {"lint.max_size": "huge"}.get(k, d)).max_size == "m"


def test_high_uncertainty_needs_a_spike_before_it():
    found = planlint.lint([S("T2", {"uncertainty": "high"})])
    assert rules(found) == [("size.uncertain", "T2")]
    grill = T("T1", kind="grill", scope=[], acceptance=[])
    assert planlint.lint([grill, S("T2", {"uncertainty": "high"}, deps=["T1"])]) == []
    # a transitive spike counts, as does a build task titled as one (already approved context too)
    spike = T("T5", scope=["spike/**"])
    spike.title = "Spike: try the parser"
    chain = [S("T7", {"uncertainty": "high"}, deps=["T6"]), T("T6", deps=["T5"], scope=["b/**"])]
    assert planlint.lint(chain, context=[spike]) == []
    assert planlint.lint([S("T2", {"uncertainty": "medium"})]) == []
    # only build tasks
    assert planlint.lint([S("T2", {"uncertainty": "high"}, kind="grill", scope=[], acceptance=[])]) == []


def test_high_risk_needs_a_human_or_review_check():
    assert rules(planlint.lint([S("T1", {"risk": "high"})])) == [("size.risk", "T1")]
    human = [*CHECK, {"id": "look", "description": "", "kind": "human", "command": "", "required": True}]
    assert planlint.lint([S("T1", {"risk": "high"}, acceptance=human)]) == []


def test_expected_files_too_many_or_outside_the_scope():
    many = {"expected_files": [f"src/a/f{i}.py" for i in range(25)]}
    assert rules(planlint.lint([S("T1", many)])) == [("size.files", "T1")]
    assert planlint.lint([S("T1", many)], limits=planlint.Limits(max_expected_files=30)) == []
    found = planlint.lint([S("T1", {"expected_files": ["src/a/x.py", "docs/y.md", "src/a/sub/*.py"]})])
    assert rules(found) == [("size.outside", "T1")] and "docs/y.md" in found[0].message
    assert "src/a" not in found[0].message.split("(")[1]
    assert planlint.lint([S("T1", {"expected_files": ["lib/**"]})]) != []


def test_lint_allow_overrides_warnings_but_not_errors():
    body = "Do it.\n\nLint allow: size.large, size.uncertain: one atomic migration"
    assert planlint.lint([S("T1", {"size": "xl", "uncertainty": "high"}, body=body)]) == []
    assert rules(planlint.lint([S("T1", {"size": "xl", "risk": "high"}, body=body)])) == [("size.risk", "T1")]
    # a whole family; words in the reason are not rules
    fam = S("T1", {"size": "xl", "risk": "high"}, body="Lint allow: size (scope is fine; acceptance too)")
    assert planlint.lint([fam]) == []
    assert planlint.allowed_rules(fam) == {"size"}
    # errors stay
    err = T("T1", scope=[], body="Lint allow: scope.missing, scope")
    assert rules(planlint.lint([err])) == [("scope.missing", "T1")]
    # proposals carry lint_allow into the body
    out = planlint.with_body_fields("Do it.", {"lint_allow": "size.large: atomic"})
    assert out.endswith("Lint allow: size.large: atomic")
    assert planlint.allowed_rules(T("T1", body=out)) == {"size.large"}
    assert set(planlint.RULES) >= {"size.large", "size.uncertain", "size.risk", "size.files", "size.outside"}
