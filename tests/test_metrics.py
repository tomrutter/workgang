"""Operational metrics derived from the event log (T46)."""
import json

import pytest
from conftest import run

from workgang import cli, metrics

T0 = 1_000_000.0
NOW = T0 + 300


class History:
    """A scripted event log: dicts shaped like ``Store._event_dict`` rows, in id order."""

    def __init__(self):
        self.events = []

    def add(self, t, type_, task, data=None, *, goal="G1", prev="", new="", run_id=0, op=""):
        self.events.append({"id": len(self.events) + 1, "ts": T0 + t, "type": type_, "task_id": task,
                            "data": data or {}, "goal_id": goal, "plan_id": "", "run_id": run_id, "session_id": "",
                            "prev_state": prev, "new_state": new, "op_id": op, "actor": "system", "reason": ""})

    def status(self, t, task, prev, new, goal="G1"):
        self.add(t, "status", task, {"from": prev, "to": new}, goal=goal, prev=prev, new=new)

    def session(self, t, task, event, run_id, goal="G1", **data):
        self.add(t, "session", task, {"event": event, **data}, goal=goal, run_id=run_id)

    def inbox(self, t, task, item, open_, typ="question", goal="G1"):
        self.add(t, "inbox", task, {"item": {"id": item, "type": typ, "open": open_}, "new": open_}, goal=goal)

    def integration(self, t, op, code, tasks, **data):
        self.add(t, "merge_op", "_integration", {"code": code, "kind": "integration", "tasks": tasks, **data},
                 goal="", op=op)


def scripted() -> list:
    h = History()
    # T1: first-pass success, through the integration queue
    h.status(0, "T1", "blocked", "ready")
    h.status(10, "T1", "ready", "running")
    h.session(10, "T1", "started", 1)
    h.session(50, "T1", "usage", 1, cost_usd=0.4, cost_source="backend")
    h.session(60, "T1", "usage", 1, cost_usd=1.0, cost_source="backend")   # cumulative: the last one counts
    h.session(70, "T1", "completed", 1, signal="complete")
    h.status(70, "T1", "running", "merging")
    h.add(80, "merge_start", "T1")                                          # waited 10 s for the merge lock
    h.add(90, "merge_step", "T1", {"step": "VALIDATING", "phase": "observed", "verdict": "passed"})
    h.add(92, "merge_step", "T1", {"step": "AWAITING_INTEGRATION", "phase": "observed"},
          prev="VALIDATING", new="AWAITING_INTEGRATION")
    h.integration(97, "M1", "candidate_built", ["T1"])                      # waited 5 s in the integration queue
    h.integration(98, "M1", "checks_passed", ["T1"])
    h.add(99, "merged", "T1", {"files": ["a.txt"]})
    h.status(100, "T1", "merging", "done")
    # T2: a question, a failed gate and a repair, then a rollback (rework) and a second landing
    h.status(0, "T2", "blocked", "ready")
    h.status(0, "T2", "ready", "running")
    h.session(0, "T2", "started", 2)
    h.session(30, "T2", "usage", 2, cost_usd=0.5, cost_source="backend")
    h.inbox(40, "T2", 1, True)
    h.session(40, "T2", "completed", 2, signal="complete")
    h.status(40, "T2", "running", "merging")
    h.add(70, "merge_start", "T2")                                          # 30 s
    h.add(75, "gate_failed", "T2", {"stage": "gate"})
    h.status(75, "T2", "merging", "ready")
    h.inbox(100, "T2", 1, False)                                            # answered after 60 s
    h.status(110, "T2", "ready", "running")
    h.session(110, "T2", "started", 3)
    h.session(120, "T2", "usage", 3, cost_usd=0.25, cost_source="backend")
    h.session(130, "T2", "completed", 3, signal="complete")
    h.status(130, "T2", "running", "merging")
    h.add(130, "merge_start", "T2")                                         # 0 s
    h.add(140, "merge_step", "T2", {"step": "VALIDATING", "phase": "observed", "verdict": "passed"})
    h.integration(145, "M2", "integration_failed", ["T2"], outcome="returned")
    h.status(150, "T2", "merging", "done")
    h.status(200, "T2", "done", "ready")                                    # rollback reopens it
    h.status(210, "T2", "ready", "running")
    h.status(220, "T2", "running", "merging")
    h.add(225, "merge_start", "T2")                                         # 5 s
    h.add(230, "merged", "T2", {"files": ["b.txt"]})
    h.status(240, "T2", "merging", "done")
    # T3 cancelled, T4 a rejected draft
    h.status(0, "T3", "blocked", "ready")
    h.status(50, "T3", "ready", "cancelled")
    h.status(5, "T4", "draft", "rejected")
    # T5 (goal G2): an agent of unknown cost fails, a question stays open, the task is abandoned
    h.status(0, "T5", "blocked", "ready", goal="G2")
    h.status(10, "T5", "ready", "running", goal="G2")
    h.session(10, "T5", "started", 4, goal="G2")
    h.session(20, "T5", "usage", 4, goal="G2", cost_usd=None, cost_source="none")
    h.session(30, "T5", "failed", 4, goal="G2", code="crashed")
    h.status(30, "T5", "running", "error", goal="G2")
    h.inbox(30, "T5", 2, True, typ="error", goal="G2")
    h.status(60, "T5", "error", "rejected", goal="G2")
    h.integration(65, "M3", "integration_failed", ["T5"], outcome="main_red")
    # transcript events are never read
    h.add(66, "assistant", "T1", {"text": "hello"})
    return sorted(h.events, key=lambda e: (e["ts"], e["id"]))


@pytest.fixture
def m():
    return metrics.compute(scripted(), now=NOW)


def test_goal_to_completion(m):
    gc = m["goal_completion"]
    rows = {g["goal_id"]: g for g in gc["goals"]}
    assert rows["G1"]["complete"] and rows["G1"]["seconds"] == 240 and rows["G1"]["tasks"] == 4
    assert not rows["G2"]["complete"] and rows["G2"]["seconds"] is None and rows["G2"]["elapsed_s"] == 300
    assert gc["count"] == 1 and gc["mean_s"] == 240


def test_time_waiting_for_humans(m):
    hw = m["human_wait"]
    assert hw["count"] == 1 and hw["total_s"] == 60
    assert hw["open"] == 1 and hw["open_age_s"] == 270
    assert hw["by_type"] == {"question": {"count": 1, "total_s": 60, "mean_s": 60, "median_s": 60, "max_s": 60}}


def test_agent_execution_time(m):
    ag = m["agent_execution"]
    assert ag["runs"] == 4 and ag["count"] == 4 and ag["total_s"] == 140 and ag["max_s"] == 60
    assert ag["unfinished"] == 0


def test_merge_queue_wait(m):
    mq = m["merge_queue_wait"]
    assert mq["count"] == 5 and mq["total_s"] == 50 and mq["max_s"] == 30 and mq["mean_s"] == 10


def test_first_pass_gate_success_and_repairs(m):
    assert m["first_pass_gate"] == {"tasks": 2, "passed": 1, "rate": 0.5}
    assert m["repair_attempts"] == {"tasks": 2, "attempts": 1, "mean": 0.5}


def test_rework_rate(m):
    assert m["rework"] == {"accepted": 2, "reworked": 1, "rate": 0.5}


def test_cost_per_accepted_task(m):
    c = m["cost"]
    assert c["total_usd"] == pytest.approx(1.75) and c["accepted_tasks"] == 2
    assert c["per_accepted_task_usd"] == pytest.approx(0.875) and c["accepted_tasks_usd"] == pytest.approx(1.75)
    assert c["unknown_cost_runs"] == 1


def test_integration_failure_rate(m):
    assert m["integration"] == {"candidates": 2, "passed": 1, "failed": 1, "main_red": 1, "failure_rate": 0.5}


def test_cancelled_abandoned_share(m):
    assert m["cancelled_abandoned"] == {"finished": 4, "cancelled": 1, "abandoned": 1, "share": 0.5,
                                        "rejected_drafts": 1}
    assert m["tasks"] == {"seen": 5, "accepted": 2, "finished": 5, "open": 0}


def test_goal_filter():
    g2 = metrics.compute(scripted(), goal="G2", now=NOW)
    assert g2["tasks"]["seen"] == 1 and g2["filters"]["goal"] == "G2"
    assert g2["integration"]["main_red"] == 1 and g2["integration"]["candidates"] == 0
    assert g2["agent_execution"]["total_s"] == 20 and g2["cost"]["per_accepted_task_usd"] is None
    assert g2["human_wait"]["open"] == 1 and g2["human_wait"]["count"] == 0
    assert g2["cancelled_abandoned"]["share"] == 1.0
    assert metrics.compute(scripted(), goal="G9", now=NOW)["events"] == 0


def test_since_filter():
    late = metrics.compute(scripted(), since=T0 + 100, now=NOW)
    assert late["agent_execution"]["total_s"] == 20 and late["agent_execution"]["runs"] == 1
    assert late["merge_queue_wait"]["count"] == 2 and late["merge_queue_wait"]["total_s"] == 5
    assert late["cost"]["total_usd"] == pytest.approx(0.25)
    assert late["rework"]["reworked"] == 1
    assert late["filters"]["since"].endswith("Z")


def test_empty_log_has_no_rates():
    m = metrics.compute([], now=NOW)
    assert m["events"] == 0 and m["first_pass_gate"]["rate"] is None and m["merge_queue_wait"]["mean_s"] is None
    assert "Metrics from 0 events" in metrics.render(m)


def test_parse_since():
    assert metrics.parse_since("7d", now=NOW) == NOW - 7 * 86400
    assert metrics.parse_since("90m", now=NOW) == NOW - 5400
    assert metrics.parse_since("1700000000") == 1_700_000_000
    assert metrics.parse_since("2026-12-01") == 1796083200
    assert metrics.parse_since("") is None
    with pytest.raises(ValueError):
        metrics.parse_since("last tuesday")


def test_render_names_every_metric(m):
    text = metrics.render(m)
    for label in ("goal to completion", "waiting for humans", "agent execution", "merge queue wait",
                  "first-pass gate success 50%", "mean repair attempts", "rework rate", "cost per accepted task  $0.88",
                  "integration failures", "cancelled or abandoned"):
        assert label in text


# ---- from a real (fake-agent) run: the API route and the CLI ----------------------------------------------
def _ran(engine):
    g = engine.create_goal("Ship it", auto_plan=False)
    p = engine.create_plan(g.id, "Main plan", with_planner=False)
    t = engine.create_task(p.id, "Solo", "build", "fake: write s.txt s\nfake: cost 0.25\nfake: commit s")
    run(engine.wait_idle())
    return g, t


def test_api_metrics(engine):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient

    from workgang.server import create_app

    g, t = _ran(engine)
    with TestClient(create_app(engine, start_engine=False), base_url="http://127.0.0.1:8765") as c:
        res = c.get("/api/metrics")   # read-only: no control key needed
        assert res.status_code == 200
        body = res.json()
        assert body["format"] == "workgang-metrics" and body["tasks"]["accepted"] == 1
        assert body["first_pass_gate"]["rate"] == 1.0 and body["cost"]["per_accepted_task_usd"] > 0.2
        assert body["agent_execution"]["runs"] == 1 and body["merge_queue_wait"]["count"] == 1
        assert c.get(f"/api/metrics?goal={g.id}").json()["tasks"]["seen"] == 1
        assert c.get("/api/metrics?goal=G999").json()["tasks"]["seen"] == 0
        assert c.get("/api/metrics?since=1d").json()["tasks"]["accepted"] == 1
        assert c.get("/api/metrics?since=nonsense").status_code == 400
        assert c.post("/api/metrics").status_code == 405


def test_cli_metrics(engine, capsys):
    g, _t = _ran(engine)
    cli.main(["metrics", "--repo", str(engine.repo)])
    out = capsys.readouterr().out
    assert "1 accepted" in out and "first-pass gate success 100% (1/1)" in out
    cli.main(["metrics", "--repo", str(engine.repo), "--json", "--goal", g.id, "--since", "1h"])
    doc = json.loads(capsys.readouterr().out)
    assert doc["filters"]["goal"] == g.id and doc["tasks"]["accepted"] == 1
    with pytest.raises(SystemExit):
        cli.main(["metrics", "--repo", str(engine.repo), "--since", "whenever"])
