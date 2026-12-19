"""Demonstration 2 (T85): tasks that share an API contract.

T1 produces ``inventory/movement.py``; T2 and T3 consume it. Nobody starts on the contract until it is on main.
T1 publishes it early (here through ``Engine.publish_contract``, standing in for the session or a person doing it),
T3 builds on it and lands, T2 starts and waits on a question. T1 then changes the contract: a person approves it,
the landed T3 is flagged in the inbox, and T2 goes back to re-check against the new version before it lands.
Between steps the Workgang process exits and a person answers from the command line.
"""
import asyncio
import json

import pytest
from harness import Demo, git

from workgang.engine import Engine
from workgang.models import InboxType, Status

pytestmark = pytest.mark.e2e

CONTRACT = "inventory/movement.py"


def snapshot(d):
    s = d.store()
    try:
        return s.inbox(), {t.id: t for t in s.tasks()}
    finally:
        s.db.close()


def events(d, task_id, kind):
    s = d.store()
    try:
        return [e for e in s.events(task_id, limit=100000) if e["type"] == kind]
    finally:
        s.db.close()


def answer(d, item, response):
    d.cli("respond", "--repo", str(d.repo), str(item.id), json.dumps(response))


def blob(d, path=CONTRACT, ref="main"):
    return git(d.repo, "rev-parse", f"{ref}:{path}").strip()


def test_shared_contract_and_a_change_to_it(tmp_path):
    d = Demo(tmp_path, "contracts")

    # 1. The producer writes v1 and asks; the consumers wait for the contract, not for the producer.
    d.run()
    items, tasks = snapshot(d)
    assert tasks["T1"].status == Status.NEEDS_INPUT
    for c in ("T2", "T3"):
        assert tasks[c].status == Status.BLOCKED, tasks[c]
        assert not events(d, c, "run_start"), f"{c} started before the contract was published"
    assert not (d.repo / CONTRACT).exists()

    # 2. Publish v1 ahead of the rest of T1.
    e = Engine(d.repo)
    try:
        out = asyncio.run(e.publish_contract("T1"))
    finally:
        e.store.db.close()
    assert out["changed"] == [CONTRACT]
    v1 = blob(d)

    # 3. Both consumers start from v1: T3 lands, T2 asks its question. Their briefing carried the contract.
    d.run()
    items, tasks = snapshot(d)
    assert tasks["T3"].status == Status.DONE
    assert tasks["T2"].status == Status.NEEDS_INPUT
    for c in ("T2", "T3"):
        brief = events(d, c, "run_start")[0]["data"]["message"]
        assert "## Contracts you build on" in brief and "def movement(sku, delta)" in brief, brief[-1500:]
        (pin,) = events(d, c, "contract_pin")
        assert pin["data"]["contracts"] == {CONTRACT: v1}

    # 4. T1 goes on to change the contract; its merge waits for a person, naming both consumers.
    (q,) = [i for i in items if i.task_id == "T1"]
    answer(d, q, {"text": "Yes, movements need a reason"})
    d.run()
    items, tasks = snapshot(d)
    (change,) = [i for i in items if i.task_id == "T1"]
    assert change.type == InboxType.REVIEW and change.payload["kind"] == "contract_change"
    assert change.payload["consumers"] == ["T2", "T3"]
    assert blob(d) == v1, "the changed contract must not land before a person decides"

    # 5. A person approves: T1 lands v2, T2 is told, the landed T3 is flagged in the inbox.
    answer(d, change, {"verdict": "approve", "text": "Reasons are needed for the audit"})
    v2 = blob(d)
    assert v2 != v1 and "reason" in (d.repo / CONTRACT).read_text(encoding="utf-8")
    items, tasks = snapshot(d)
    assert tasks["T1"].status == Status.DONE
    (flag,) = [i for i in items if i.task_id == "T3"]
    assert flag.payload["kind"] == "contract_stale" and flag.payload["by"] == "T1"
    assert events(d, "T1", "contract_change")[-1]["data"]["notified"] == {"T2": "queued", "T3": "flagged"}

    # 6. T2 finishes on a branch built on v1: it goes back once to re-check, then lands validated with v2.
    (q2,) = [i for i in items if i.task_id == "T2"]
    answer(d, q2, {"text": "In memory"})
    d.run()
    items, tasks = snapshot(d)
    assert tasks["T2"].status == Status.DONE
    (rc,) = events(d, "T2", "contract_recheck")
    assert rc["data"]["changes"] == [{"path": CONTRACT, "pinned": v1, "new": v2}]
    resumed = events(d, "T2", "run_start")[-1]["data"]["message"]
    assert f"{CONTRACT} you consume changed on main" in resumed
    versions = events(d, "T2", "contract_versions")
    assert versions and all(v["data"]["contracts"] == {CONTRACT: v2} for v in versions), \
        "T2 landed without being validated against the new contract"

    # 7. A person checks the landed T3 against v2 and acknowledges.
    answer(d, flag, {"text": "net() only reads sku and delta; still fits"})
    items, tasks = snapshot(d)
    assert not items
    assert all(t.status == Status.DONE for t in tasks.values())
    decisions = (d.repo / ".workgang" / "context" / "decisions.md").read_text(encoding="utf-8")
    assert "Approved a change to the published contract `inventory/movement.py`" in decisions
    assert "Checked T3, already landed, against the contract inventory/movement.py as changed by T1." in decisions

    subjects = git(d.repo, "log", "--format=%s", "main").splitlines()
    # T1's own v1 commit drops out in its rebase: the publish commit already put that content on main
    for s in ("workgang: T1 publishes contract inventory/movement.py", "Movements carry a reason", "Add a movement ledger",
              "Add a net movement summary"):
        assert s in subjects, (s, subjects)
    d.assert_consistent()   # includes: the project's tests pass on main
    d.report("contracts")
