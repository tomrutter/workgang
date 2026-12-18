"""Interface contracts between dependent tasks (T26; decision T25)."""
import sys

import pytest
from conftest import git, run

from workgang import contracts, dag, planlint, specs
from workgang.models import InboxType, Kind, Status, Task

FAIL = f'"{sys.executable}" -c "import sys; sys.exit(3)"'


def T(tid, *, deps=(), produces=None, consumes=None, status=Status.BLOCKED, scope=None):
    return Task(id=tid, plan_id="P1", title=tid, kind=Kind.BUILD, status=status, depends_on=list(deps),
                produces=contracts.normalise_produces(produces), consumes=contracts.normalise_consumes(consumes),
                scope=list(scope or []))


# ==== declaration =============================================================================
def test_produces_and_consumes_normalise():
    got = contracts.normalise_produces(["./api/a.md", {"path": "api\\b.json", "check": "python check.py"},
                                        {"path": "api/c.md", "check": {"id": "c-ok", "command": "x", "required": False}}])
    assert [e["path"] for e in got] == ["api/a.md", "api/b.json", "api/c.md"]
    assert got[0]["check"] is None
    assert got[1]["check"] == {"id": "contract.api.b.json", "description": "", "kind": "command",
                               "command": "python check.py", "required": True}
    assert got[2]["check"]["id"] == "c-ok" and got[2]["check"]["required"] is False
    assert contracts.normalise_consumes("db/schema.sql, api/a.md\napi/a.md") == ["db/schema.sql", "api/a.md"]
    assert contracts.normalise_consumes(None) == [] and contracts.normalise_produces([]) == []


@pytest.mark.parametrize("value, msg", [
    (["api/*.md"], "pattern"),
    (["../x.md"], r"'\.\.'"),
    (["api/"], "not a file path"),
    (["a.md", "./a.md"], "listed twice"),
    ([{"path": "a.md", "owner": "me"}], "unknown key"),
    ([{"path": "a.md", "check": {"kind": "human", "description": "look"}}], "command check"),
    ([{"path": "a.md", "check": {"id": "x", "command": "a"}}, {"path": "b.md", "check": {"id": "x", "command": "b"}}],
     "used twice"),
    ([3], "repo path"),
])
def test_bad_produces_are_refused(value, msg):
    with pytest.raises(ValueError, match=msg):
        contracts.normalise_produces(value)


def test_contract_check_id_must_not_clash_with_acceptance():
    prod = contracts.normalise_produces([{"path": "a.md", "check": {"id": "tests", "command": "x"}}])
    with pytest.raises(ValueError, match="also an acceptance check id"):
        contracts.validate_task(prod, [{"id": "tests", "kind": "command", "command": "y", "description": "",
                                        "required": True}])


def test_task_files_round_trip(tmp_path):
    t = T("T1", produces=["api/a.md", {"path": "api/b.json", "check": "python check.py"},
                          {"path": "api/c.md", "check": {"id": "c", "command": "x", "required": False}}],
          consumes=["db/schema.sql"])
    path = specs.write_task(tmp_path, t)
    meta, _ = specs.parse(path.read_text())
    assert meta["produces"] == ["api/a.md", {"path": "api/b.json", "check": "python check.py"},
                                {"path": "api/c.md", "check": {"id": "c", "kind": "command", "command": "x",
                                                               "required": False}}]
    assert meta["consumes"] == ["db/schema.sql"] and meta["schema"] == specs.SCHEMA_VERSION == 2
    (_, _, (back,)) = specs.load_all(tmp_path)
    assert back.produces == t.produces and back.consumes == t.consumes


def test_bad_contract_in_a_task_file_names_the_file(tmp_path):
    f = tmp_path / ".workgang/plans/P1/tasks/T1.md"
    f.parent.mkdir(parents=True)
    f.write_text("---\nschema: 2\nid: T1\ntitle: x\nproduces:\n- api/*.md\n---\nbody\n")
    with pytest.raises(ValueError, match=r"\.workgang/plans/P1/tasks/T1\.md: produces\[0\]"):
        specs.load_all(tmp_path)


# ==== graph and readiness =====================================================================
def test_consumes_adds_an_implicit_edge():
    a, b, c = T("A", produces=["api.md"]), T("B", consumes=["api.md"]), T("C", deps=["B"])
    assert contracts.edges([a, b, c]) == {"A": [], "B": ["A"], "C": ["B"]}
    assert dag.dependants([a, b, c])["A"] == ["B"]
    assert dag.ancestors([a, b, c])["C"] == frozenset({"A", "B"})
    assert dag.critical_path_lengths([a, b, c])["A"] == 3.0
    assert dag.downstream_counts([a, b, c])["A"] == 2
    with pytest.raises(dag.CycleError):
        dag.validate([T("A", produces=["api.md"], deps=["B"]), b])


def test_ready_when_the_contract_is_on_main_not_when_the_producer_is_done():
    a, b = T("A", produces=["api.md"], status=Status.RUNNING), T("B", consumes=["api.md"])
    by_id = {"A": a, "B": b}
    assert not dag.deps_satisfied(b, by_id)
    assert not dag.deps_satisfied(b, by_id, published={})
    assert dag.deps_satisfied(b, by_id, published={"api.md": "abc"})
    a.status = Status.DONE   # without git information, a done producer means ready
    assert dag.deps_satisfied(b, by_id)
    # an explicit dependency still waits for the task to finish
    c = T("C", deps=["A"], consumes=["api.md"])
    a.status = Status.RUNNING
    assert not dag.deps_satisfied(c, {"A": a, "C": c}, published={"api.md": "abc"})
    # a rejected producer of a contract that never reached main blocks the consumer
    a.status = Status.REJECTED
    assert dag.blocked_by_rejection(b, by_id, published={}) == ["A"]
    assert dag.blocked_by_rejection(b, by_id, published={"api.md": "abc"}) == []


def test_lint_rules_for_contracts():
    tasks = [T("A", produces=["api/a.md", "web/x.md"], scope=["api/**"]), T("B", consumes=["api/a.md", "nope.md"]),
             T("C", produces=["api/a.md"], scope=["api/**"]), T("D", produces=["d.md"], consumes=["d.md"])]
    found = planlint.lint(tasks)
    got = {(f.rule, f.task) for f in found if f.rule.startswith("contract.")}
    assert got == {("contract.scope", "A"), ("contract.producer", "B"), ("contract.producers", "A"),
                   ("contract.self", "D")}
    assert all(f.severity == planlint.ERROR for f in found if f.rule.startswith("contract."))
    assert not [f for f in planlint.lint([T("A", produces=["api/a.md"], scope=["api/**"]),
                                          T("B", consumes=["api/a.md"])]) if f.rule.startswith("contract.")]


# ==== engine ==================================================================================
def plan_of(engine):
    g = engine.create_goal("Ship it", auto_plan=False)
    return engine.create_plan(g.id, "Main plan", with_planner=False)


def test_contracts_persist_in_the_store_and_files(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "API", "build", "fake: ask Q?", scope=["api/**"],
                           produces=[{"path": "api/a.md", "check": "true"}])
    u = engine.create_task(p.id, "Use", "build", consumes="api/a.md")
    assert engine.store.task(t.id).produces[0]["check"]["command"] == "true"
    assert engine.store.task(u.id).consumes == ["api/a.md"]
    assert engine.task_detail(t.id)["task"]["produces"][0]["path"] == "api/a.md"
    engine.edit_task(u.id, consumes=[])
    assert engine.store.task(u.id).consumes == []
    c = engine.create_task(p.id, "C", "build", consumes=["api/a.md"])
    with pytest.raises(dag.CycleError):   # C consumes T's contract, so T can't depend on C
        engine.edit_task(t.id, depends_on=[c.id])


def test_publish_refuses_what_the_task_does_not_produce_and_failing_checks(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "API", "build", "fake: write api/a.md v1\nfake: write api/b.md v1\nfake: ask Q?",
                           scope=["api/**"], produces=["api/a.md", {"path": "api/b.md", "check": FAIL}])

    async def go():
        await engine.wait_idle()
        assert engine.store.task(t.id).status == Status.NEEDS_INPUT
        with pytest.raises(ValueError, match="does not produce"):
            await engine.publish_contract(t.id, ["api/c.md"])
        with pytest.raises(ValueError, match="contract check failed"):
            await engine.publish_contract(t.id, ["api/b.md"])
        out = await engine.publish_contract(t.id, ["api/a.md"])
        assert out["changed"] == ["api/a.md"]
        again = await engine.publish_contract(t.id, ["api/a.md"])
        assert again["changed"] == []

    run(go())
    assert (repo / "api/a.md").exists() and not (repo / "api/b.md").exists()
    ev = [e for e in engine.store.events(t.id) if e["type"] == "evidence"]
    assert ev, "the failing contract check is recorded as evidence"
    assert git(repo, "status", "--porcelain") == ""


def test_failing_contract_check_sends_the_producer_back(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "API", "build", "fake: write api/a.md v1\nfake: commit a", scope=["api/**"],
                           produces=[{"path": "api/a.md", "check": FAIL}])

    async def go():
        await engine.wait_idle()

    run(go())
    t2 = engine.store.task(t.id)
    assert t2.status == Status.ERROR and "contract" in t2.error
    assert not (repo / "api/a.md").exists()


def test_change_without_started_consumers_needs_no_decision(engine, repo):
    p = plan_of(engine)
    (repo / "api").mkdir()
    (repo / "api/a.md").write_text("v0\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "contract v0")
    t = engine.create_task(p.id, "API", "build", "fake: write api/a.md v1\nfake: commit a", scope=["api/**"],
                           produces=["api/a.md"])
    engine.create_task(p.id, "Later", "grill", "fake: ask Q?", depends_on=[t.id], consumes=["api/a.md"])

    async def go():
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE
    assert (repo / "api/a.md").read_text().strip() == "v1"


def test_refused_change_goes_back_and_approval_messages_a_waiting_consumer(engine, repo):
    p = plan_of(engine)
    prod = engine.create_task(p.id, "API", "build", "fake: write api/a.md v1\nfake: ask Finish?\n"
                              "fake: write api/a.md v2\nfake: commit v2", scope=["api/**"], produces=["api/a.md"])
    cons = engine.create_task(p.id, "Client", "build", "fake: ask Which client?", scope=["src/**"],
                              consumes=["api/a.md"])

    async def go():
        await engine.wait_idle()
        await engine.publish_contract(prod.id)
        engine.poke()
        await engine.wait_idle()
        assert engine.store.task(cons.id).status == Status.NEEDS_INPUT   # started, pinned v1, waiting
        (q,) = engine.store.inbox(task_id=prod.id)
        await engine.respond(q.id, {"answers": {"q1": "yes"}})
        await engine.wait_idle()
        (item,) = engine.store.inbox(task_id=prod.id)
        assert item.payload["kind"] == "contract_change" and item.payload["consumers"] == [cons.id]
        await engine.respond(item.id, {"verdict": "changes", "text": "keep v1"})
        await engine.wait_idle()
        # sent back with the reason; it kept v2, so finishing again asks again
        statuses = [e["data"]["to"] for e in engine.store.events(prod.id) if e["type"] == "status"]
        assert statuses[-3:] == ["ready", "running", "needs_input"]
        resumed = [e["data"]["message"] for e in engine.store.events(prod.id) if e["type"] == "run_start"][-1]
        assert "did not approve your change to the published contract(s) api/a.md" in resumed
        assert "keep v1" in resumed
        (item2,) = engine.store.inbox(task_id=prod.id)
        await engine.respond(item2.id, {"verdict": "approve"})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(prod.id).status == Status.DONE
    mail = engine.store.get_setting(f"mail:{cons.id}", [])
    assert any(f"{prod.id} (API) changed the contract api/a.md" in m for m in mail)
    change = [e["data"] for e in engine.store.events(prod.id) if e["type"] == "contract_change"]
    assert [c["state"] for c in change] == ["proposed", "refused", "proposed", "approved"]
    assert change[-1]["notified"] == {cons.id: "queued"}
    item = next(i for i in engine.store.inbox(open_only=False, task_id=prod.id) if i.type == InboxType.REVIEW)
    assert item.payload["changes"][0]["old"] == item.payload["changes"][0]["consumers"][0]["pinned"]
