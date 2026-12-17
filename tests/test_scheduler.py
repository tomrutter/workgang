"""Scheduling order and the machine-readable reason every non-running task carries (Engine.schedule)."""
import argparse
import time

import pytest
from conftest import run

from workgang import cli
from workgang.engine import REASON_RULES, sched_reason
from workgang.models import InboxType, Kind, Mode, Status


def plan_of(engine, priority=0, title="Main plan"):
    g = engine.create_goal("Ship it", auto_plan=False)
    p = engine.create_plan(g.id, title, with_planner=False)
    if priority:
        engine.edit_plan(p.id, priority=priority)
    return p


def reasons(engine):
    return engine.schedule().reasons


def rule(engine, task_id):
    r = reasons(engine).get(task_id)
    return r and r["rule"]


def mark_running(engine, task_id):
    engine.store.set_status(task_id, Status.RUNNING)


# ---- priority and tie-break rules -----------------------------------------------------------------
def order(engine):
    return [t.id for t in engine.candidates()]


def test_attended_mode_puts_human_tasks_first(engine):
    p = plan_of(engine)
    b = engine.create_task(p.id, "Build", "build", priority=5)
    g = engine.create_task(p.id, "Ask", "grill")
    engine.refresh()
    assert order(engine) == [g.id, b.id]
    engine.set_mode(Mode.UNATTENDED)
    assert order(engine) == [b.id]


def test_plan_priority_beats_task_priority(engine):
    low = plan_of(engine, title="Low")
    high = plan_of(engine, priority=3, title="High")
    a = engine.create_task(low.id, "A", "build", priority=9)
    b = engine.create_task(high.id, "B", "build")
    engine.refresh()
    assert order(engine) == [b.id, a.id]


def test_task_priority_then_critical_path_then_age(engine):
    p = plan_of(engine)
    old = engine.create_task(p.id, "Old", "build")
    long = engine.create_task(p.id, "Long chain", "build", estimate=1)
    engine.create_task(p.id, "After long", "build", depends_on=[long.id], estimate=3)
    newer = engine.create_task(p.id, "Newer", "build")
    urgent = engine.create_task(p.id, "Urgent", "build", priority=1)
    engine.refresh()
    # priority first, then the longest remaining chain, then creation order
    assert order(engine) == [urgent.id, long.id, old.id, newer.id]


def test_schedule_starts_in_candidate_order_and_tick_follows_it(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    b = engine.create_task(p.id, "B", "build", priority=2)
    c = engine.create_task(p.id, "C", "build")
    engine.set_max_parallel(2)
    engine.refresh()
    sch = engine.schedule()
    assert sch.start == [b.id, a.id]
    assert sch.reasons[b.id]["rule"] == "starting" and sch.reasons[b.id]["detail"]["queue_position"] == 1
    assert sch.reasons[c.id]["rule"] == "concurrency_limit"

    async def go():
        started = await engine.tick()
        assert started == [b.id, a.id]
        await engine.shutdown()

    run(go())


# ---- one test per reason --------------------------------------------------------------------------
def test_reason_shape_and_rule_names(engine):
    r = sched_reason("blocked_by", "blocked by T1", tasks=["T1"], statuses={"T1": "ready"})
    assert r == {"rule": "blocked_by", "label": REASON_RULES["blocked_by"], "text": "blocked by T1",
                 "tasks": ["T1"], "inbox": [], "detail": {"statuses": {"T1": "ready"}}}
    with pytest.raises(AssertionError):
        sched_reason("no_such_rule", "x")
    assert engine.snapshot()["reason_rules"] == REASON_RULES


def test_running_tasks_have_no_reason_and_every_other_task_has_one(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    b = engine.create_task(p.id, "B", "build", depends_on=[a.id])
    engine.refresh()
    mark_running(engine, a.id)
    rs = reasons(engine)
    assert a.id not in rs
    assert set(rs) == {t.id for t in engine.store.tasks()} - {a.id}
    assert rs[b.id]["rule"] == "blocked_by"


def test_blocked_by_names_unfinished_dependencies(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    b = engine.create_task(p.id, "B", "build")
    c = engine.create_task(p.id, "C", "build", depends_on=[a.id, b.id])
    engine.refresh()
    engine.store.set_status(b.id, Status.REJECTED)
    r = reasons(engine)[c.id]
    assert r["rule"] == "blocked_by" and r["tasks"] == [a.id, b.id]
    assert r["detail"]["statuses"] == {a.id: "ready", b.id: "rejected"}
    assert r["detail"]["rejected"] == [b.id]
    assert a.id in r["text"] and "re-plan" in r["text"]


def test_scope_overlap_names_the_other_task(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "API", "build", scope=["packages/api/**"])
    b = engine.create_task(p.id, "API tests", "build", scope=["packages/api/tests/**"])
    w = engine.create_task(p.id, "Web", "build", scope=["packages/web/**"])
    engine.set_max_parallel(3)
    engine.refresh()
    sch = engine.schedule()
    assert sch.start == [a.id, w.id]
    r = sch.reasons[b.id]
    assert r["rule"] == "scope_overlap" and r["tasks"] == [a.id] and a.id in r["text"]
    # a running task holds its scope too
    mark_running(engine, a.id)
    assert rule(engine, b.id) == "scope_overlap"
    assert engine.schedule().waiting_on(a.id) == [b.id]
    engine.config.data.setdefault("scope", {})["avoid_overlap"] = False
    assert rule(engine, b.id) == "starting"


def test_concurrency_limit(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    b = engine.create_task(p.id, "B", "build")
    engine.set_max_parallel(1)
    engine.refresh()
    mark_running(engine, a.id)
    sch = engine.schedule()
    r = sch.reasons[b.id]
    assert r["rule"] == "concurrency_limit" and r["tasks"] == [a.id]
    assert r["detail"] == {"limit": 1, "queue_position": 1}
    assert sch.capacity == "at max parallel sessions"


def test_needs_human_lists_open_inbox_items(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Ask", "grill", "fake: ask Which database?")
    run(engine.wait_idle())
    (item,) = engine.store.inbox()
    r = reasons(engine)[t.id]
    assert r["rule"] == "needs_human" and r["inbox"] == [item.id]
    assert r["detail"]["types"] == [str(InboxType.QUESTION)] and "question" in r["text"]


def test_waiting_external_and_draft(engine):
    p = plan_of(engine)
    x = engine.create_task(p.id, "Data", "external")
    engine.refresh()
    r = reasons(engine)[x.id]
    assert r["rule"] == "waiting_external" and len(r["inbox"]) == 1
    d = engine._new_task(p.id, "Proposed", "build", status=Status.DRAFT)
    assert rule(engine, d.id) == "draft"


def test_mode_does_not_start_this_kind(engine):
    p = plan_of(engine)
    g = engine.create_task(p.id, "Ask", "grill")
    r = engine.create_task(p.id, "Doc", "review")
    engine.set_mode(Mode.UNATTENDED)
    engine.refresh()
    rs = reasons(engine)
    assert rs[g.id]["rule"] == rs[r.id]["rule"] == "mode_kind"
    assert rs[g.id]["detail"] == {"mode": "unattended", "kind": "grill"}


def test_task_cap_reached(engine):
    engine.set_mode(Mode.UNATTENDED)
    engine.set_caps("unattended", max_tasks=1)
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    b = engine.create_task(p.id, "B", "build")
    engine.refresh()
    engine.store.start_run(a.id, None, "unattended", "build", None)
    engine.store.set_status(a.id, Status.ERROR, error="boom")
    sch = engine.schedule()
    r = sch.reasons[b.id]
    assert r["rule"] == "cap_reached" and r["detail"]["cap"] == "mode_tasks"
    engine.store.set_status(a.id, Status.READY)
    assert rule(engine, a.id) == "starting"      # already counted in this window: may resume


def test_spending_cap_and_daily_budget_reached(engine):
    engine.set_mode(Mode.UNATTENDED)
    engine.set_caps("unattended", max_usd=0.25)
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    b = engine.create_task(p.id, "B", "build")
    engine.refresh()
    run_id = engine.store.start_run(a.id, None, "unattended", "build", None)
    engine.store.end_run(run_id, cost_usd=0.3)
    r = reasons(engine)[b.id]
    assert r["rule"] == "cap_reached" and r["detail"]["cap"] == "mode_usd" and "spending cap" in r["text"]
    time.sleep(0.01)
    engine.reset_caps("unattended")
    assert rule(engine, b.id) == "starting"
    engine.config.data.setdefault("limits", {})["daily_budget_usd"] = 0.1
    engine.store.add_spend(a.id, 0.2)
    r = reasons(engine)[b.id]
    assert r["rule"] == "cap_reached" and r["detail"]["cap"] == "daily_usd"


def test_task_budget_reached(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    engine.refresh()
    engine.config.data.setdefault("limits", {})["task_budget_usd"] = 0.5
    engine.store.add_spend(a.id, 0.5)
    assert rule(engine, a.id) == "budget_reached"


def test_paused_mode_and_usage_limit(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    engine.refresh()
    engine.set_mode(Mode.PAUSED)
    assert rule(engine, a.id) == "paused"
    assert engine.schedule().capacity == "paused"
    engine.set_mode(Mode.ATTENDED)
    engine.store.set_setting("paused_until", time.time() + 600)
    r = reasons(engine)[a.id]
    assert r["rule"] == "usage_limit" and "usage limit" in r["text"] and r["detail"]["queue_position"] == 1


def test_sign_in_problem_and_checkout_off_main(engine, monkeypatch, repo):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    engine.refresh()
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    engine.config.data["claude"].update(runner="claude", auth="api_key")
    assert rule(engine, a.id) == "auth"
    engine.config.data["claude"]["runner"] = "fake"
    monkeypatch.setattr(engine.git, "current_branch", lambda: "feature")
    assert rule(engine, a.id) == "not_on_main"


def test_lifecycle_states(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build", "fake: write src/a.txt a\nfake: commit a")
    run(engine.wait_idle())
    b = engine.create_task(p.id, "B", "build")
    c = engine.create_task(p.id, "C", "build")
    d = engine.create_task(p.id, "D", "build")
    engine.refresh()
    assert rule(engine, a.id) == "finished"
    engine.store.update_task(b.id, taken_over=True)
    assert rule(engine, b.id) == "taken_over"
    engine.store.set_status(c.id, Status.RUNNING)
    engine.store.set_status(c.id, Status.MERGING)
    assert rule(engine, c.id) == "merging"
    engine.store.set_status(c.id, Status.PR_OPEN, pr_number=7)
    r = reasons(engine)[c.id]
    assert r["rule"] == "pr_open" and r["detail"]["pr"] == 7
    engine.store.set_status(d.id, Status.READY)
    engine.store.set_status(d.id, Status.ERROR, error="gate failed\nmore")
    r = reasons(engine)[d.id]
    assert r["rule"] == "error" and "gate failed" in r["text"] and "more" not in r["text"]


def test_every_rule_is_covered():
    covered = {"starting", "blocked_by", "scope_overlap", "concurrency_limit", "needs_human", "waiting_external",
               "draft", "mode_kind", "cap_reached", "budget_reached", "paused", "usage_limit", "auth",
               "not_on_main", "taken_over", "merging", "pr_open", "error", "finished"}
    assert covered == set(REASON_RULES)


# ---- surfaces: snapshot, GET /api/tasks/<id>, workgang status ---------------------------------------
def test_reasons_in_snapshot_detail_and_api(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    b = engine.create_task(p.id, "B", "build", depends_on=[a.id])
    engine.refresh()
    snap = engine.snapshot()
    by_id = {t["id"]: t for t in snap["tasks"]}
    assert by_id[a.id]["schedule_reason"]["rule"] == "starting"
    assert by_id[b.id]["schedule_reason"]["rule"] == "blocked_by"
    detail = engine.task_detail(b.id)
    assert detail["schedule_reason"]["tasks"] == [a.id] and detail["task"]["schedule_reason"]["rule"] == "blocked_by"

    pytest.importorskip("httpx")
    from starlette.testclient import TestClient

    from workgang.server import create_app
    with TestClient(create_app(engine, start_engine=False)) as c:
        assert c.get(f"/api/tasks/{b.id}").json()["schedule_reason"]["rule"] == "blocked_by"
        assert c.get("/api/state").json()["tasks"][1]["schedule_reason"]["tasks"] == [a.id]


def test_status_command_prints_reasons(engine, repo, capsys):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build")
    b = engine.create_task(p.id, "B", "build", depends_on=[a.id])
    cli.cmd_status(argparse.Namespace(repo=str(repo), json=False, fake=True))
    out = capsys.readouterr().out
    assert f"why: blocked by {a.id} (ready) [blocked_by]" in out
    assert "why: starts on the next scheduler pass [starting]" in out
    assert b.id in out and Kind.BUILD in out
