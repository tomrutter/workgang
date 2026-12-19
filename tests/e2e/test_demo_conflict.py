"""Demonstration 3 (T86): a deliberately conflicting integration.

Part a (scenario ``conflict``): two tasks write the same file in parallel. The first lands; the second's rebase
conflicts, so the gate sends it back with the conflict; it rebases, keeps both and lands. Main never holds a
half-applied change.

Part b (scenario ``semantic``): two reports both register as ``daily``. Each passes its own gate; together they fail
the project's tests. The integration gate stops the batch: main is unchanged, the candidate branch and logs are kept
with each task's commits recorded, and the inbox blames no one. A person splits the batch; the first lands alone,
and the second is blamed only because it then fails on its own.
"""
import json

import pytest
from harness import Demo, git

from workgang.integration import INTEGRATION_ID
from workgang.models import Status

pytestmark = pytest.mark.e2e


def snapshot(d):
    s = d.store()
    try:
        return s.inbox(), {t.id: t for t in s.tasks()}
    finally:
        s.db.close()


def events(d, task_id, kind=None):
    s = d.store()
    try:
        return [e for e in s.events(task_id, limit=100000) if kind is None or e["type"] == kind]
    finally:
        s.db.close()


def test_textual_conflict_goes_back_and_lands(tmp_path):
    d = Demo(tmp_path, "conflict")
    d.run()
    _, tasks = snapshot(d)
    assert all(t.status == Status.DONE for t in tasks.values()), {t.id: t.status for t in tasks.values()}
    (failed,) = events(d, "T2", "gate_failed")
    assert failed["data"]["stage"] == "rebase"
    assert "inventory/report.py" in failed["data"]["output"]
    assert tasks["T2"].fix_attempts == 1 and tasks["T1"].fix_attempts == 0
    # T2 landed only after the fix: its first commit never reached main on its own
    subjects = git(d.repo, "log", "--format=%s", "main").splitlines()
    assert subjects.index("Keep both reports in inventory/report.py") < subjects.index("Add a low-stock report")
    for sha in git(d.repo, "rev-list", "main").split():   # no commit on main holds conflict markers
        text = git(d.repo, "show", f"{sha}:inventory/report.py") if "inventory/report.py" in \
            git(d.repo, "ls-tree", "-r", "--name-only", sha) else ""
        assert "<<<<<<<" not in text and ">>>>>>>" not in text
    report = (d.repo / "inventory" / "report.py").read_text(encoding="utf-8")
    assert "low_stock" in report and "total_quantity" in report
    d.assert_consistent()
    d.report("conflict-textual")


def test_semantic_conflict_is_stopped_and_blamed_only_on_evidence(tmp_path):
    d = Demo(tmp_path, "semantic")
    d.run(timeout=300)
    items, tasks = snapshot(d)
    assert tasks["T1"].status == Status.DONE                       # the warm-up landed alone
    before = d.main_sha()
    (item,) = [i for i in items if i.payload.get("kind") == "integration_batch"]
    assert item.payload["tasks"] == ["T2", "T3"] and item.payload["blame"] is None
    assert "No task is blamed" in item.payload["reason"]
    branch = item.payload["branch"]
    assert git(d.repo, "rev-parse", "--verify", f"refs/heads/{branch}")
    assert (d.repo / item.payload["log_dir"] / "candidate.json").exists()
    cand = json.loads((d.repo / item.payload["log_dir"] / "candidate.json").read_text(encoding="utf-8"))
    assert [r["task_id"] for r in cand["tasks"]] == ["T2", "T3"]
    built = [e for e in events(d, INTEGRATION_ID, "merge_op") if e["data"].get("code") == "candidate_built"
             and [c["task"] for c in e["data"]["constituents"]] == ["T2", "T3"]]
    assert built and all(c["validated"] for c in built[0]["data"]["constituents"])
    for f in ("inventory/report_a.py", "inventory/report_b.py"):    # main holds neither half of the batch
        assert f not in git(d.repo, "ls-tree", "-r", "--name-only", "main")

    # a person splits the batch: each task is tried alone, in order
    d.cli("respond", "--repo", str(d.repo), str(item.id), json.dumps({"action": "split"}))
    d.run(timeout=300)
    items, tasks = snapshot(d)
    assert tasks["T2"].status == Status.DONE
    assert tasks["T3"].status in (Status.READY, Status.ERROR, Status.NEEDS_INPUT) and tasks["T3"].fix_attempts >= 1
    out = events(d, "T3", "gate_failed")[0]["data"]["output"]
    assert "Why this task: T3 failed the integration checks on its own" in out
    assert "report_b.py" not in git(d.repo, "ls-tree", "-r", "--name-only", "main")
    assert git(d.repo, "merge-base", "--is-ancestor", before, "main") == ""
    d.assert_consistent()
    d.report("conflict-semantic")
