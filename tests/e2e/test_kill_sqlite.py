"""T91: the real Workgang process is killed in the middle of a large SQLite write.

``bulk-write@N`` (tests/e2e/entry.py) makes the Nth database transaction of a run keep inserting padded rows
(megabytes, uncommitted) until the process is killed. Afterwards the database must pass SQLite's integrity check,
hold none of the half-written rows, and the next run must finish every task exactly once.
"""
import sqlite3

import pytest
from harness import Demo

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("nth", [1, 8, 20, 30])   # store open (migration), scheduling, sessions, landing
def test_kill_during_large_sqlite_write(tmp_path, nth):
    d = Demo(tmp_path, "crash")
    d.kill(d.hold(f"bulk-write@{nth}"))
    con = sqlite3.connect(d.repo / ".workgang" / "state.db")
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("SELECT COUNT(*) FROM events WHERE type = 'bulk'").fetchone()[0] == 0
    finally:
        con.close()
    d.run_until_settled()
    d.assert_consistent()
    rep = d.report(f"kill-sqlite-{nth}")
    assert all(t["status"] == "done" and t["landed_sha"] for t in rep["tasks"]), rep["tasks"]
