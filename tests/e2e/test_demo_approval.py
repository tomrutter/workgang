"""Demonstration 4 (T87): a task that needs human approval.

The task asks a question, then its merge waits on a required human check. Between steps the Workgang process
exits and a person answers from the command line, as they would from the inbox. Three endings: pass, fail then
pass, and waive. A session (an agent) can neither decide the check nor waive it.
"""
import asyncio
import json

import pytest
from harness import Demo, git

from workgang.engine import Engine
from workgang.models import InboxType, Status

pytestmark = pytest.mark.e2e


def open_items(d):
    s = d.store()
    try:
        return s.inbox(), {t.id: t for t in s.tasks()}
    finally:
        s.db.close()


def answer(d, item, response):
    d.cli("respond", "--repo", str(d.repo), str(item.id), json.dumps(response))


def reach_the_check(d):
    """Run until the task asks; answer; run until the merge waits on the human check. Returns the check item."""
    d.run()
    (q,), tasks = open_items(d)
    assert q.type == InboxType.QUESTION and tasks["T1"].status == Status.NEEDS_INPUT
    answer(d, q, {"text": "Below 5"})
    d.run()
    (c,), tasks = open_items(d)
    assert c.type == InboxType.CHECK and c.payload["check_id"] == "signoff"
    assert tasks["T1"].status == Status.MERGING
    # nothing lands while the human check is pending (main only gained Workgang's record of the answer)
    assert "Add a low-stock report" not in git(d.repo, "log", "--format=%s", "main").splitlines()
    assert not (d.repo / "inventory" / "report.py").exists()
    return c


def landed_once(d):
    subjects = git(d.repo, "log", "--format=%s", "main").splitlines()
    assert subjects.count("Add a low-stock report") == 1, subjects
    d.assert_consistent()


def test_pass(tmp_path):
    d = Demo(tmp_path, "approval")
    c = reach_the_check(d)

    # an agent relaying through MCP may not decide or waive a human check
    e = Engine(d.repo)
    try:
        with pytest.raises(ValueError, match="only a person"):
            asyncio.run(e.waive_check("T1", "signoff", "looks fine to me", actor="agent"))
        with pytest.raises(ValueError, match="only a person"):
            asyncio.run(e.respond(c.id, {"verdict": "pass"}, actor="agent"))
    finally:
        e.store.db.close()

    answer(d, c, {"verdict": "pass", "by": "Warehouse lead"})
    landed_once(d)
    s = d.store()
    try:
        human = [x for x in s.evidence("T1") if x["check_id"] == "signoff"]
        assert [x["status"] for x in human] == ["passed"]
    finally:
        s.db.close()
    d.report("approval-pass")


def test_fail_goes_back_for_a_fix_then_passes(tmp_path):
    d = Demo(tmp_path, "approval")
    c = reach_the_check(d)
    answer(d, c, {"verdict": "fail", "text": "Use a threshold of 10 for fasteners."})
    items, tasks = open_items(d)
    assert tasks["T1"].status != Status.DONE and tasks["T1"].fix_attempts == 1
    assert not [i for i in items if i.type == InboxType.CHECK], "the failed check isn't silently re-asked"
    d.run()                                                     # the session gets the feedback and finishes again
    (c2,), tasks = open_items(d)
    assert c2.type == InboxType.CHECK and c2.id != c.id          # asked again, for the new candidate
    answer(d, c2, {"verdict": "pass"})
    landed_once(d)
    s = d.store()
    try:
        assert [x["status"] for x in s.evidence("T1") if x["check_id"] == "signoff"] == ["failed", "passed"]
        assert s.task("T1").status == Status.DONE
    finally:
        s.db.close()
    d.report("approval-fail-then-pass")


def test_waive_needs_a_reason_and_is_logged(tmp_path):
    d = Demo(tmp_path, "approval")
    reach_the_check(d)
    with pytest.raises(AssertionError):                         # refused: no reason
        d.cli("waive", "--repo", str(d.repo), "T1", "signoff", "--reason", " ")
    d.cli("waive", "--repo", str(d.repo), "T1", "signoff", "--reason", "Lead is away; threshold agreed by email",
          "--by", "Tom")
    landed_once(d)
    decisions = (d.repo / ".workgang" / "context" / "decisions.md").read_text(encoding="utf-8")
    assert "Lead is away; threshold agreed by email" in decisions
    s = d.store()
    try:
        waivers = [x for x in s.events("T1", limit=100000) if x["type"] == "waiver"]
        assert len(waivers) == 1
        assert [x["status"] for x in s.evidence("T1") if x["check_id"] == "signoff"] == ["waived"]
    finally:
        s.db.close()
    d.report("approval-waived")
