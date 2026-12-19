"""T83: the harness itself, on the ``smoke`` scenario (one build task)."""
import pytest
from harness import Demo, git

from workgang.models import Status

pytestmark = pytest.mark.e2e


def test_smoke_runs_to_the_end(tmp_path):
    d = Demo(tmp_path, "smoke")
    d.run()
    d.assert_consistent()
    rep = d.report("smoke")
    (t,) = rep["tasks"]
    assert t["status"] == "done" and t["landed_sha"]
    assert [e["status"] for e in t["evidence"]] == ["passed"]
    assert "Add a low-stock report" in git(d.repo, "log", "--format=%s", "main").splitlines()
    assert (d.repo / "inventory" / "report.py").exists()


def test_kill_while_held_then_restart(tmp_path):
    """The driver can stop the real process at a fault point, kill it and restart it."""
    d = Demo(tmp_path, "smoke")
    before = d.main_sha()
    p = d.hold("gate.before")
    d.kill(p)
    assert d.main_sha() == before                       # killed before anything landed
    d.run()
    d.assert_consistent()
    rep = d.report("smoke-killed")
    assert rep["kills"] == 1 and rep["tasks"][0]["status"] == "done"
    s = d.store()
    try:
        assert s.tasks()[0].status == Status.DONE
    finally:
        s.db.close()
