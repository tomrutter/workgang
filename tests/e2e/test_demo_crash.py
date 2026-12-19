"""Demonstration 5 (T88): the real Workgang process is killed during a landing, and again while it recovers.

Each case holds the process at a fault point of the first task's landing and kills it (TerminateProcess or SIGKILL:
no clean-up runs), restarts it and kills it again at a step the recovery goes through, then lets it finish. Every
task must land exactly once at a validated commit, with nothing left behind.
"""
import pytest
from harness import Demo, git

pytestmark = pytest.mark.e2e

PR_CASES = [
    ("gate.during", "push.after"),                 # gate running; then the branch pushed, not recorded
    ("push.after", "pr.after_create"),             # pushed, not recorded; then the PR opened, number not recorded
    ("pr.after_create", "prsync.after_fetch"),     # PR exists, not recorded; then merged and fetched, main not moved
    ("prsync.after_cas", "prsync.after_fetch"),    # local main moved to the remote's; then T2's merge fetched
]

CASES = [
    # (first kill, second kill during the restarted run's recovery)
    ("gate.during", "land.after_cas"),             # gate command running; then just after main moved
    ("rebase.during", "gate.during"),              # rebase left in progress; then the re-run gate
    ("land.after_cas", "finish.after_ledger"),     # main moved, nothing recorded; then mid-finish
    ("finish.after_ledger", "finish.after_status_done"),
]


@pytest.mark.parametrize("land,first,second", [("merge", *c) for c in CASES] + [("pr", *c) for c in PR_CASES],
                         ids=[f"merge-{c[0]}" for c in CASES] + [f"pr-{c[0]}" for c in PR_CASES])
def test_kill_during_merge_and_recovery(tmp_path, land, first, second):
    d = Demo(tmp_path, "crash", land=land)
    before = d.main_sha()
    d.kill(d.hold(first))
    d.kill(d.hold(second))
    d.run_until_settled()
    d.assert_consistent()
    rep = d.report(f"crash-{land}-{first}")
    assert rep["kills"] == 2
    assert all(t["status"] == "done" and t["landed_sha"] for t in rep["tasks"]), rep["tasks"]
    subjects = git(d.repo, "log", "--format=%s", f"{before}..main").splitlines()
    for module in ("report", "search"):
        assert subjects.count(f"Add inventory.{module}") == 1, subjects       # landed once, never twice
    for t in rep["tasks"]:
        assert sum(1 for s in subjects if s.startswith(f"workgang: {t['id']} done")) == 1, subjects
    if land == "pr":
        assert sorted(pr["head"] for pr in d.pull_requests().values()) == ["workgang/T1", "workgang/T2"]
