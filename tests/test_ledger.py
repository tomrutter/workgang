"""Session and commit ledgers, cost by area, resettable caps and per-session budgets, cost provenance."""
import dataclasses
import json
import sqlite3
import time

import pytest
from conftest import run

from workgang import ledger, pricing
from workgang import store as store_mod
from workgang.config import Config
from workgang.engine import Engine
from workgang.models import InboxType, Mode, Status
from workgang.runner.fake import FAKE_CAPABILITIES, FakeRunner
from workgang.runner.protocol import Usage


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


# ---- usage records with cost provenance (T43) -------------------------------------------------------------
COSTLESS = dataclasses.replace(FAKE_CAPABILITIES, usage=frozenset({"tokens", "context", "turns"}),
                               budget_enforcement="none")


def costless_engine(repo, tmp_path, caps=COSTLESS):
    """An engine whose fake backend reports tokens but no cost (like most agent CLIs)."""
    (repo / ".workgang").mkdir()
    (repo / ".workgang" / "config.toml").write_text(
        f'[git]\nworktree_root = "{(tmp_path / "wt").as_posix()}"\n'
        '[gate]\ncommands = ["python -c \\"import sys; sys.exit(0)\\""]\n'
        '[claude]\nrunner = "fake"\n[questions]\nlive_wait_min_attended = 0\n')
    e = Engine(repo, runner=FakeRunner(capabilities=caps))
    e.init_project()
    e.sync_from_files()
    return e


def table(version, sonnet_in, sonnet_out):
    return pricing.PriceTable.from_dict({"version": version, "models": {
        "claude-sonnet-5-5": {"input": sonnet_in, "output": sonnet_out}}})


def test_the_bundled_price_table_is_versioned_and_prices_reported_model_ids():
    t = pricing.bundled()
    assert t.version and t.currency == "USD"
    p = t.price_for("claude-opus-5-5")
    assert (p.input, p.output, p.cache_read) == (4.0, 20.0, 0.2)
    # provider prefixes, context markers, Bedrock versions and snapshot dates are the same model
    for alias in ("claude-opus-5-5[1m]", "us.anthropic.claude-opus-5-5-v1:0", "opus", "CLAUDE-OPUS-5-5"):
        assert t.price_for(alias) == p, alias
    assert t.price_for("gpt-5") is None and t.price_for("") is None
    assert t.estimate("claude-opus-5-5", {"input_tokens": 1_000_000, "output_tokens": 100_000,
                                          "cache_read_tokens": 1_000_000, "cache_write_tokens": 0}) == 6.2
    with pytest.raises(ValueError):
        pricing.PriceTable.from_dict({"models": {}})


def test_resolve_labels_every_cost_with_its_source():
    t = table("v1", 2.0, 10.0)
    tokens = dict(input_tokens=1_000_000, output_tokens=100_000, model="claude-sonnet-5-5")
    reported = pricing.resolve(Usage(cost_usd=1.5, cost_source="backend", **tokens), t, now=5.0)
    assert (reported.cost_source, reported.cost_usd, reported.reported_usd) == ("reported", 1.5, 1.5)
    assert (reported.estimate_usd, reported.price_version, reported.priced_at) == (3.0, "v1", 5.0)
    estimated = pricing.resolve(Usage(**tokens), t)
    assert (estimated.cost_source, estimated.cost_usd, estimated.reported_usd) == ("estimated", 3.0, None)
    local = pricing.resolve(Usage(auth_mode="local", **tokens), t)
    assert (local.cost_source, local.cost_usd, local.estimate_usd) == ("local", 0.0, None)
    # missing usage is unavailable, not zero: no usage at all, no tokens, or a model the table doesn't know
    for u in (None, Usage(), Usage(input_tokens=10, model="mystery-model")):
        rec = pricing.resolve(u, t)
        assert (rec.cost_source, rec.cost_usd) == ("unavailable", None)
    assert set(pricing.COST_SOURCES) == {"reported", "estimated", "unavailable", "local"}


def test_a_reported_run_stores_tokens_model_backend_and_its_estimate(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Priced", "build", "fake: tokens 1000000 100000 claude-sonnet-5-5\nfake: cost 0.5")
    run(engine.wait_idle())
    (r,) = engine.store.runs(task_id=t.id)
    assert r["cost_source"] == "reported" and abs(r["cost_usd"] - 0.501) < 1e-9 and r["reported_usd"] == r["cost_usd"]
    assert (r["backend"], r["model"], r["input_tokens"], r["output_tokens"]) == ("fake", "claude-sonnet-5-5",
                                                                                1_000_000, 100_000)
    assert r["estimate_usd"] == 3.0 and r["price_version"] == pricing.bundled().version and r["priced_at"]
    (spend,) = engine.store.db.execute("SELECT cost_source FROM spend WHERE task_id=?", (t.id,)).fetchall()
    assert spend["cost_source"] == "reported"


def test_missing_usage_is_unavailable_not_zero(repo, tmp_path):
    engine = costless_engine(repo, tmp_path)
    p = plan_of(engine)
    known = engine.create_task(p.id, "Tokens", "build", "fake: tokens 1000000 0 claude-sonnet-5-5")
    unknown = engine.create_task(p.id, "Nothing", "build", "fake: write x.txt 1\nfake: commit x")
    run(engine.wait_idle())
    (r,) = engine.store.runs(task_id=unknown.id)
    assert r["result"] == "completed" and r["cost_source"] == "unavailable" and r["cost_usd"] is None
    (e,) = engine.store.runs(task_id=known.id)
    assert e["cost_source"] == "estimated" and e["cost_usd"] == 2.0 and e["reported_usd"] is None
    assert engine.store.task(known.id).cost_usd == 2.0
    s = engine.ledger_summary()
    assert s["unavailable_runs"] == 1 and s["total_usd"] == 2.0 and s["total_source"] == "mixed"
    assert s["total_sources"] == {"estimated": 2.0, "unavailable": 0.0}


def test_every_cost_figure_in_the_ledger_summary_has_a_source_label(engine):
    p = plan_of(engine)
    engine.create_task(p.id, "One", "build", "fake: cost 0.2\nfake: write packages/a/x.py 1\nfake: commit a")
    engine.create_task(p.id, "Two", "build", "fake: cost 0.1\nfake: fail nope", scope=["packages/b/**"])
    run(engine.wait_idle())
    s = engine.ledger_summary()
    labels = set(pricing.COST_SOURCES) | {"mixed", "none"}
    seen = 0

    def walk(o):
        nonlocal seen
        if isinstance(o, dict):
            for k in o:
                if k in ("cost_usd", "total_usd", "today_usd"):
                    label = o.get("cost_source") if k == "cost_usd" else o.get(k.replace("_usd", "_source"))
                    assert label in labels, (k, o)
                    seen += 1
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(json.loads(ledger.dumps(s)))
    assert seen > 20
    assert s["total_source"] == "reported" and {r["cost_source"] for r in s["recent_runs"]} == {"reported"}
    assert {d["cost_source"] for d in s["by_day"]} <= {"reported", "none"}
    assert all(a["cost_source"] == "reported" for a in s["by_area"] if a["cost_usd"])


def test_recalculating_changes_estimates_but_never_reported_figures(repo, tmp_path):
    engine = costless_engine(repo, tmp_path)
    p = plan_of(engine)
    est = engine.create_task(p.id, "Estimated", "build", "fake: tokens 1000000 100000 claude-sonnet-5-5")
    run(engine.wait_idle())
    # a reported run with tokens, as Claude records it
    rep = engine.create_task(p.id, "Reported", "build", "fake: complete")
    run_id = engine.store.start_run(rep.id, None, "attended", "build", None)
    engine.store.end_run(run_id, result="completed", **pricing.resolve(
        Usage(cost_usd=0.75, cost_source="backend", input_tokens=1_000_000, model="claude-sonnet-5-5")).columns())
    engine.store.add_spend(rep.id, 0.75)
    before = engine.store.task(est.id).cost_usd
    assert before == 3.0

    out = ledger.recalculate(engine.store, table("v2", 4.0, 20.0))
    assert out["price_version"] == "v2" and out["runs"] == 2 and out["delta_usd"] == 3.0
    (e,) = engine.store.runs(task_id=est.id)
    assert (e["cost_source"], e["cost_usd"], e["estimate_usd"], e["price_version"]) == ("estimated", 6.0, 6.0, "v2")
    assert engine.store.task(est.id).cost_usd == 6.0
    r = [x for x in engine.store.runs(task_id=rep.id) if x["id"] == run_id][0]
    assert (r["cost_source"], r["cost_usd"], r["reported_usd"]) == ("reported", 0.75, 0.75)
    assert (r["estimate_usd"], r["price_version"]) == (4.0, "v2")
    assert engine.store.task(rep.id).cost_usd == 0.75
    # a table that no longer prices the model leaves the last estimate's cost in place but clears the estimate
    ledger.recalculate(engine.store, pricing.PriceTable.from_dict({"version": "v3", "models": {}}))
    (e,) = engine.store.runs(task_id=est.id)
    assert e["cost_usd"] == 6.0 and e["estimate_usd"] is None and e["price_version"] == ""


def test_runs_from_before_the_migration_keep_reported_costs_and_unknown_zeroes(tmp_path):
    path = tmp_path / "state.db"
    con = sqlite3.connect(path)
    for stmt in store_mod.SCHEMA.split(";"):
        if stmt.strip():
            con.execute(stmt)
    for _, step in store_mod.DB_MIGRATIONS[:9]:
        step(con)
    con.execute("PRAGMA user_version = 9")
    con.execute("INSERT INTO runs(task_id,mode,kind,started_at,ended_at,cost_usd,result) "
                "VALUES('T1','attended','build',1,2,0.4,'completed')")
    con.execute("INSERT INTO runs(task_id,mode,kind,started_at,ended_at,cost_usd,result) "
                "VALUES('T1','attended','build',3,4,0,'completed')")
    con.execute("INSERT INTO spend(day,task_id,usd) VALUES('2026-01-01','T1',0.4)")
    con.commit()
    con.close()
    s = store_mod.Store(path)
    assert s.migrated_from == 9 and store_mod.DB_VERSION == 10
    old, zero = sorted(s.runs(), key=lambda r: r["id"])
    assert (old["cost_source"], old["cost_usd"], old["reported_usd"]) == ("reported", 0.4, 0.4)
    assert (zero["cost_source"], zero["cost_usd"]) == ("unavailable", None)
    assert s.db.execute("SELECT cost_source FROM spend").fetchone()[0] == "reported"
    # re-running the step on a migrated database changes nothing
    store_mod._db_migration_10(s.db)
    assert [r["cost_source"] for r in sorted(s.runs(), key=lambda r: r["id"])] == ["reported", "unavailable"]
    s.db.close()


def test_claude_results_become_token_counts_and_the_main_model():
    from workgang.runner.claude import main_model, result_tokens
    assert result_tokens({"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 11,
                          "cache_creation_input_tokens": 13}) == {
        "input_tokens": 5, "output_tokens": 7, "cache_read_tokens": 11, "cache_write_tokens": 13}
    assert result_tokens(None) == {}
    assert main_model({"claude-haiku-5-5": {"outputTokens": 10},
                       "opus[1m]": {"outputTokens": 900, "canonicalModel": "claude-opus-5-5"}}) == "claude-opus-5-5"
    assert main_model(None) == ""


def test_a_run_interrupted_by_workgang_stopping_is_not_charged_its_allowance():
    from workgang import ledger
    run = {"cost_usd": None, "cost_source": "unavailable", "budget_usd": 5.0}
    assert ledger.charged_usd(run) == 5.0                                   # unknown cost: its whole allowance
    assert ledger.charged_usd({**run, "result": "interrupted"}) == 0.0     # a crash or restart: nothing more
    assert ledger.charged_usd({**run, "result": "interrupted", "cost_usd": 0.4}) == 0.4
