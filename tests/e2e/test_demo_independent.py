"""Demonstration 1 (T84): a feature split into independent tasks, run three at a time."""
import itertools
import json

import pytest
from harness import Demo, git

pytestmark = pytest.mark.e2e


def test_independent_tasks_land_in_parallel(tmp_path):
    d = Demo(tmp_path, "independent")
    d.run()
    d.assert_consistent()
    rep = d.report("independent")

    s = d.store()
    try:
        tasks = s.tasks()
        assert len(tasks) == 4 and all(str(t.status) == "done" for t in tasks)
        for t in tasks:
            (op,) = [o for o in s.merge_ops(t.id) if o["state"] == "COMPLETED"]
            # evidence for the commit that landed, and nothing landed that the gate didn't validate
            assert op["landed_sha"] == op["validated_sha"]
            passed = [x for x in s.evidence(t.id) if x["status"] == "passed"]
            assert any(x["sha"] == op["landed_sha"] for x in passed), (t.id, passed)
            assert t.fix_attempts == 0
        assert not s.inbox(open_only=False), "no human was needed"
        runs = s.db.execute("SELECT task_id, started_at, ended_at FROM runs WHERE ended_at IS NOT NULL").fetchall()
        assert {r["task_id"] for r in runs} == {t.id for t in tasks}            # the ledger has every session
        overlapping = [(a["task_id"], b["task_id"]) for a, b in itertools.combinations(runs, 2)
                       if a["started_at"] < b["ended_at"] and b["started_at"] < a["ended_at"]]
        assert overlapping, "sessions should have run at the same time"
    finally:
        s.db.close()

    subjects = git(d.repo, "log", "--format=%s", "main").splitlines()
    for module in ("report", "search", "totals", "csvout"):
        assert subjects.count(f"Add inventory.{module}") == 1
        assert (d.repo / "inventory" / f"{module}.py").exists()
    assert rep["human_interventions"] == 0

    # the exported timeline has each task's whole history, from ready to done
    export = json.loads(d.cli("events", "--repo", str(d.repo), "--task", "T1", "--json"))
    states = [e["new_state"] for e in export["events"] if e["type"] == "status"]
    assert states[0] == "ready" and "running" in states and "merging" in states and states[-1] == "done", states
