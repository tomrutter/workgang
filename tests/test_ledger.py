"""Session and commit ledgers, cost by area, resettable caps and per-session budgets."""
import time

from conftest import run

from workgang import ledger
from workgang.config import Config
from workgang.models import InboxType, Mode, Status


def plan_of(engine, scope=None):
    g = engine.create_goal("Mono", auto_plan=False)
    return engine.create_plan(g.id, "Packages", with_planner=False, scope=scope)


def test_areas_mapping(engine, repo):
    cfg = repo / ".workgang/config.toml"
    cfg.write_text(cfg.read_text() + '\n[[gate.scoped]]\nname = "api"\npaths = ["packages/api/**"]\ncommands = []\n')
    areas = ledger.Areas(Config.load(repo))
    assert areas.of("packages/api/src/x.py") == "api"                 # gate group name wins
    assert areas.of("packages/web/src/x.ts") == "packages/web"        # package root
    assert areas.of("src/workgang/x.py") == "src"
    assert areas.of("README.md") == "(root)"
    assert areas.of_scope(["packages/web/**", "docs/*.md"]) == ["packages/web", "docs"]


def test_runs_and_commits_are_recorded(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Two packages", "build",
                           "fake: cost 0.30\nfake: write packages/api/a.py 1\nfake: commit api\n"
                           "fake: write packages/web/b.ts 1\nfake: write packages/web/c.ts 2\nfake: commit web")
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE and abs(task.cost_usd - 0.301) < 1e-9

    (r,) = engine.store.runs(task_id=t.id)
    assert r["result"] == "completed" and r["mode"] == "attended" and abs(r["cost_usd"] - 0.301) < 1e-9

    (merge,) = [e for e in engine.ledger_commits() if e["type"] == "merge"]
    assert merge["task_id"] == t.id and [c["subject"] for c in merge["commits"]] == ["web", "api"]
    assert merge["areas"] == {"packages/api": 1, "packages/web": 2} and merge["files"] == 3
    workgang_commits = [e for e in engine.ledger_commits() if e["type"] == "workgang"]
    assert any(t.id in e["subject"] for e in workgang_commits)          # the "done" spec commit

    by_area = {a["area"]: a for a in engine.ledger_summary()["by_area"]}
    assert abs(by_area["packages/web"]["cost_usd"] - 0.301 * 2 / 3) < 1e-6
    assert abs(by_area["packages/api"]["cost_usd"] - 0.301 / 3) < 1e-6


def test_unmerged_cost_goes_to_scope_area(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Fails", "build", "fake: cost 0.2\nfake: fail nope", scope=["packages/api/**"])
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.ERROR
    by_area = {a["area"]: a for a in engine.ledger_summary()["by_area"]}
    assert abs(by_area["packages/api"]["cost_usd"] - 0.201) < 1e-9


def test_session_budget_stops_a_run(engine):
    engine.set_session_budget(0.5)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Spendy", "build", "fake: cost 0.4\nfake: cost 0.4\nfake: write x.txt 1")
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.ERROR and abs(task.cost_usd - 0.5) < 1e-9
    (item,) = engine.store.inbox()
    assert item.type == InboxType.ERROR and item.payload["kind"] == "budget"
    assert engine.store.runs(task_id=t.id)[0]["result"] == "budget"
    assert engine.store.runs(task_id=t.id)[0]["budget_usd"] == 0.5

    async def retry():
        await engine.task_action(t.id, "retry")      # resumes; the next run gets a fresh 0.5 session cap
        await engine.wait_idle()

    run(retry())
    assert engine.store.task(t.id).status == Status.DONE


def test_mode_spending_cap_blocks_new_work_until_reset(engine):
    engine.set_mode(Mode.UNATTENDED)
    engine.set_caps("unattended", max_usd=0.25)
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build", "fake: cost 0.3")
    b = engine.create_task(p.id, "B", "build")
    engine.set_max_parallel(1)
    run(engine.wait_idle())
    assert engine.store.task(a.id).status == Status.ERROR          # stopped at the 0.25 remaining
    assert engine.store.task(b.id).status == Status.READY
    st = engine.caps_status("unattended")
    assert st["reached"] and "spending cap" in engine.capacity_reason()
    assert engine.budget_for(engine.store.task(b.id)) == 0.0

    time.sleep(0.01)
    engine.reset_caps("unattended")
    assert engine.caps_status("unattended")["used_usd"] == 0 and engine.capacity_reason() is None
    run(engine.wait_idle())
    assert engine.store.task(b.id).status == Status.DONE


def test_task_count_cap_allows_resumes_but_no_new_tasks(engine):
    engine.config.data["questions"]["live_wait_min_attended"] = 0
    engine.set_caps("attended", max_tasks=1)
    p = plan_of(engine)
    a = engine.create_task(p.id, "Asks", "build", "fake: ask Which?")
    b = engine.create_task(p.id, "Other", "build")

    async def go():
        await engine.wait_idle()
        assert engine.store.task(a.id).status == Status.NEEDS_INPUT
        assert engine.store.task(b.id).status == Status.READY          # cap: one task per window
        (item,) = engine.store.inbox()
        await engine.respond(item.id, {"answers": {"q1": "this"}})
        await engine.wait_idle()                                       # A resumes: already counted

    run(go())
    assert engine.store.task(a.id).status == Status.DONE
    assert engine.store.task(b.id).status == Status.READY
    assert engine.caps_status("attended")["reached"]
    engine.reset_caps("attended")
    run(engine.wait_idle())
    assert engine.store.task(b.id).status == Status.DONE


def test_caps_are_per_mode(engine):
    engine.set_caps("unattended", max_usd=0.001)
    p = plan_of(engine)
    t = engine.create_task(p.id, "Attended work", "build", "fake: cost 0.5")
    run(engine.wait_idle())                                            # attended: no cap
    assert engine.store.task(t.id).status == Status.DONE
    assert engine.caps_status("unattended")["used_usd"] == 0


def test_rollback_marks_commits(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "A", "build")
    run(engine.wait_idle())

    async def rb():
        engine.set_mode(Mode.PAUSED)
        await engine.rollback(t.id)

    run(rb())
    kinds = {e["kind"] for e in engine.ledger_commits() if e["type"] == "merge"}
    assert kinds == {"rolled_back"}
