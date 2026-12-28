"""Release tests for 0.3, cost and limits (the external review's section 7; task T60).

One named test per release gate, all on the fake backend (no real agent, no money spent):

- a session cap stops or parks the session as documented (``docs/ledger-and-caps.md``);
- a daily cap prevents new tasks from starting;
- missing usage data is labelled unavailable rather than treated as zero spend;
- a local model session is not represented as evidence that compute was free.

Each test drives the engine as a user would (caps, the inbox, "Resume the session") and checks the outcome in the
runs ledger, the inbox, the scheduler's reasons and the HTTP API, not only the task's status. Fixtures stay in this
module (``repo`` and ``engine`` come from the top-level ``tests/conftest.py``); nothing sleeps for a fixed time:
the engine is waited on with ``Engine.wait_idle``, which polls with a deadline."""
from __future__ import annotations

import time

import pytest
from conftest import run

from workgang import ledger, pricing
from workgang.models import InboxType, Status
from workgang.runner import Capabilities
from workgang.runner.fake import FAKE_CAPABILITIES, FakeBackend

LOCAL_URL = "http://127.0.0.1:8765"


def _caps(**kw) -> Capabilities:
    return Capabilities.from_dict(kw, FAKE_CAPABILITIES)


# a backend that reports tokens and turns but never a cost (like most other agent CLIs)
NO_COST = _caps(usage=["tokens", "context", "turns"], budget_enforcement="none")
# one that reports nothing at all: no cost, no tokens, no turns
NOTHING = _caps(usage=["context"], budget_enforcement="none")


class LocalFake(FakeBackend):
    """The fake backend signed in to a local model server, as ``ClaudeBackend`` is with ``claude.auth = "local"``:
    it labels its usage ``auth_mode = "local"`` and reports no dollar cost (Claude Code's figure means nothing there)."""

    async def _work(self, s, spec, *args, **kwargs):
        s.set_usage(auth_mode="local")
        await super()._work(s, spec, *args, **kwargs)


@pytest.fixture
def plan(engine) -> str:
    g = engine.create_goal("Release", auto_plan=False)
    return engine.create_plan(g.id, "Cost plan", with_planner=False).id


def _api_ledger(engine) -> dict:
    """``GET /api/ledger/costs``, as the Ledger page reads it."""
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient

    from workgang.server import create_app
    with TestClient(create_app(engine, start_engine=False), base_url=LOCAL_URL) as c:
        r = c.get("/api/ledger/costs")
        assert r.status_code == 200, r.text
        return r.json()


def _resume(engine, task_id: str) -> None:
    async def go():
        await engine.task_action(task_id, "retry")     # the inbox's "Resume the session"
        await engine.wait_idle()
    run(go())


# ---- a session cap stops or parks the session as documented -------------------------------------------------
def test_session_cap_stops_or_parks_the_session_as_documented(engine, plan):
    """docs/ledger-and-caps.md: a run that hits its session cap is stopped and lands in the inbox; "Resume the
    session" continues the same session with a fresh allowance. Checked for the dollar cap (enforced by the backend,
    result ``budget``) and for a non-dollar cap (enforced by Workgang mid-run, result ``cap``), and for usage that only
    arrives when the run ends (the run is parked, not nudged into another run)."""
    # 1. the dollar session cap: $0.40 + $0.40 against $0.50 stops the run at the cap, before the write
    engine.set_session_budget(0.5)
    spendy = engine.create_task(plan, "Spendy", "build",
                                "fake: cost 0.4\nfake: cost 0.4\nfake: write src/spendy.txt 1\nfake: commit spendy")
    run(engine.wait_idle())
    task = engine.store.task(spendy.id)
    assert task.status == Status.ERROR and abs(task.cost_usd - 0.5) < 1e-9          # stopped at the cap, not past it
    (item,) = engine.store.inbox(task_id=spendy.id)
    assert item.type == InboxType.ERROR and item.payload["kind"] == "budget"
    (r1,) = engine.store.runs(task_id=spendy.id)
    assert r1["result"] == "budget" and r1["budget_usd"] == 0.5 and r1["cost_source"] == "reported"

    _resume(engine, spendy.id)
    assert engine.store.task(spendy.id).status == Status.DONE
    runs = sorted(engine.store.runs(task_id=spendy.id), key=lambda r: r["started_at"])
    assert len(runs) == 2 and runs[1]["budget_usd"] == 0.5                          # a fresh session allowance
    assert runs[1]["session_id"] == r1["session_id"]                                # the same session, resumed
    assert not engine.store.inbox(task_id=spendy.id)
    engine.set_session_budget(0)

    # 2. a turn cap, enforced by Workgang while the run waits: a backend that reports nothing is still stopped
    engine.runner = FakeBackend(NOTHING)
    engine.config.data["limits"]["session_max_turns"] = 2
    busy = engine.create_task(plan, "Busy", "build", "fake: write a.txt 1\nfake: write b.txt 2\nfake: write c.txt 3\n"
                                                     "fake: sleep 600\nfake: write d.txt 4\nfake: commit busy")
    started = time.monotonic()
    run(engine.wait_idle())
    assert time.monotonic() - started < 300                                         # stopped, not waited out
    assert engine.store.task(busy.id).status == Status.ERROR
    (item,) = engine.store.inbox(task_id=busy.id)
    assert item.type == InboxType.ERROR and item.payload["kind"] == "budget"
    assert item.payload["cap"] == "session_turns" and "model turns" in item.payload["reason"]
    (r2,) = engine.store.runs(task_id=busy.id)
    assert r2["result"] == "cap" and r2["turns"] >= 3
    assert any(e["type"] == "cap_reached" for e in engine.store.events(busy.id))

    engine.config.data["limits"]["session_max_turns"] = 0
    engine.runner._cursor[busy.id] = 4                                              # resume after the sleep
    _resume(engine, busy.id)
    assert engine.store.task(busy.id).status == Status.DONE

    # 3. usage that arrives only when the run ends: over the cap and the work unfinished, so it is parked
    engine.runner = FakeBackend()
    engine.config.data["limits"]["session_max_tokens"] = 1000
    late = engine.create_task(plan, "Late", "build", "fake: tokens 5000 1000 claude-sonnet-4-5\nfake: noop")
    run(engine.wait_idle())
    assert engine.store.task(late.id).status == Status.ERROR
    (item,) = engine.store.inbox(task_id=late.id)
    assert item.payload["kind"] == "budget" and item.payload["cap"] == "session_tokens"
    assert item.payload["used"] == 6000
    (r3,) = engine.store.runs(task_id=late.id)
    assert r3["result"] == "cap"                                                    # parked, not nudged into a 2nd run


# ---- a daily cap prevents new tasks from starting -----------------------------------------------------------
def test_daily_cap_prevents_new_tasks_from_starting(engine, plan):
    """Each daily cap, once used up, holds every task that has not started: the dollar budget, a usage cap (tokens)
    and the task count. Held tasks never reach the backend, and the scheduler says which daily cap holds them."""
    engine.set_max_parallel(1)

    def never_started(task_id: str) -> bool:
        return (not engine.store.runs(task_id=task_id)
                and not any(c["task"] == task_id for c in engine.runner.calls)
                and engine.store.task(task_id).status == Status.READY)

    # the daily dollar budget: A spends it (stopped at the $0.25 left), C never starts
    engine.config.data["limits"]["daily_budget_usd"] = 0.25
    a = engine.create_task(plan, "A", "build", "fake: cost 0.3")
    c = engine.create_task(plan, "C", "build")                        # independent: held by the cap alone
    run(engine.wait_idle())
    assert engine.store.task(a.id).status == Status.ERROR
    (r,) = engine.store.runs(task_id=a.id)
    assert r["budget_usd"] == 0.25 and r["result"] == "budget"
    assert never_started(c.id)
    day = engine.daily_status()
    assert "daily spending cap" in day["reached"] and "daily budget" in engine.capacity_reason()
    assert engine.budget_for(engine.store.task(c.id)) == 0.0
    reason = engine.schedule().reasons[c.id]
    assert reason["rule"] == "cap_reached" and "daily budget" in reason["text"]

    # a daily usage cap (tokens): today's runs already used 6000; a cap of 5000 holds C as well
    engine.config.data["limits"]["daily_budget_usd"] = 0
    engine.store.close_inbox_for(a.id)
    engine.store.set_status(a.id, Status.CANCELLED, actor="user", reason="test")
    rid = engine.store.start_run(a.id, None, "attended", "build", None)
    engine.store.end_run(rid, result="completed", **pricing.resolve(
        {"input_tokens": 6000, "model": "claude-sonnet-4-5", "cost_usd": 0.0, "cost_source": "backend"}).columns())
    engine.config.data["limits"]["daily_max_tokens"] = 5000
    run(engine.wait_idle())
    assert never_started(c.id)
    reason = engine.schedule().reasons[c.id]
    assert reason["rule"] == "cap_reached" and reason["detail"]["cap"] == "daily_tokens"
    assert "daily token cap reached" in engine.capacity_reason()

    # the daily task count: today A already ran, so a cap of 1 starts no new task, while lifting it starts C
    engine.config.data["limits"]["daily_max_tokens"] = 0
    engine.config.data["limits"]["daily_max_tasks"] = 1
    run(engine.wait_idle())
    assert never_started(c.id)
    reason = engine.schedule().reasons[c.id]
    assert reason["rule"] == "cap_reached" and reason["detail"]["cap"] == "daily_tasks"
    assert engine.daily_status()["used"]["tasks"] == 1

    engine.config.data["limits"]["daily_max_tasks"] = 0
    run(engine.wait_idle())
    assert engine.store.task(c.id).status == Status.DONE                         # held only by the caps


def test_daily_task_cap_still_lets_a_started_task_resume(engine, plan):
    """The other half of the documented task-count rule: a task that already ran today may resume; no new one
    starts."""
    engine.set_max_parallel(1)
    engine.config.data["limits"]["daily_max_tasks"] = 1
    asks = engine.create_task(plan, "Asks", "build", "fake: ask Which?")
    other = engine.create_task(plan, "Other", "build")

    async def go():
        await engine.wait_idle()
        assert engine.store.task(asks.id).status == Status.NEEDS_INPUT
        assert engine.store.task(other.id).status == Status.READY
        (item,) = engine.store.inbox(task_id=asks.id)
        await engine.respond(item.id, {"answers": {"q1": "this"}})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(asks.id).status == Status.DONE
    assert engine.store.task(other.id).status == Status.READY and not engine.store.runs(task_id=other.id)


# ---- missing usage data is labelled unavailable, not zero spend ---------------------------------------------
def test_missing_usage_is_labelled_unavailable_not_zero_spend(engine, plan):
    """A run whose backend reported no cost, and whose tokens can't be priced, is ``unavailable``: recorded as
    NULL (not $0), listed apart from the totals in the ledger and the API, and charged against dollar caps at the
    allowance it was started with, never as free."""
    engine.runner = FakeBackend(NO_COST)
    engine.set_session_budget(0.5)
    engine.config.data["limits"]["daily_budget_usd"] = 1.0
    engine.set_max_parallel(1)
    blank = engine.create_task(plan, "No usage", "build", "fake: write src/blank.txt 1\nfake: commit blank")
    mystery = engine.create_task(plan, "Unpriced model", "build",
                                 "fake: tokens 2000 500 mystery-model\nfake: write src/m.txt 1\nfake: commit m",
                                 depends_on=[blank.id])
    held = engine.create_task(plan, "Held", "build", depends_on=[mystery.id])
    run(engine.wait_idle())
    assert engine.store.task(blank.id).status == Status.DONE
    assert engine.store.task(mystery.id).status == Status.DONE

    for t in (blank, mystery):
        (r,) = engine.store.runs(task_id=t.id)
        assert r["result"] == "completed"
        assert r["cost_source"] == "unavailable" and r["cost_usd"] is None             # unknown, not $0
        assert r["reported_usd"] is None and r["estimate_usd"] is None
    (m,) = engine.store.runs(task_id=mystery.id)
    assert (m["input_tokens"], m["output_tokens"], m["model"]) == (2000, 500, "mystery-model")   # usage still kept

    # the ledger: unknown costs are counted apart and labelled, never folded into totals as $0
    for s in (engine.ledger_summary(), _api_ledger(engine)):
        assert s["unavailable_runs"] == 2
        assert s["total_source"] == "unavailable" and s["today_source"] == "unavailable"
        assert s["total_sources"] == {"unavailable": 0.0}
        assert {r["cost_source"] for r in s["recent_runs"]} == {"unavailable"}
        assert all(r["cost_usd"] is None for r in s["recent_runs"])
        assert {d["cost_source"] for d in s["by_day"]} <= {"unavailable", "none"}
        assert "unavailable" in {d["cost_source"] for d in s["by_day"]}

    # the caps: each unknown run counts at its $0.50 allowance, so two of them use up the $1 daily budget
    day = engine.daily_status()
    assert day["used"]["unknown_runs"] == 2 and abs(day["used"]["usd"] - 1.0) < 1e-9
    assert day["used"]["known_usd"] == 0 and day["reached"]
    assert engine.store.task(held.id).status == Status.READY and not engine.store.runs(task_id=held.id)
    assert engine.budget_for(engine.store.task(held.id)) == 0.0

    # and with no allowance to charge it at, an unknown cost fills a dollar cap rather than counting as $0
    engine.set_session_budget(0)
    engine.config.data["limits"]["daily_budget_usd"] = 0
    usage = ledger.usage([{**m, "budget_usd": None}])
    assert usage["unknown_runs"] == 1 and usage["uncharged_runs"] == 1 and usage["usd"] == 0.0
    engine.store.db.execute("UPDATE runs SET budget_usd=NULL")
    engine.store.db.commit()
    engine.set_caps("attended", max_usd=100.0)
    st = engine.caps_status("attended")
    assert st["uncharged_runs"] == 2 and "unknown cost" in st["reached"]
    assert "unknown cost" in engine.capacity_reason()


# ---- a local model session is not evidence that compute was free ---------------------------------------------
def test_local_model_session_is_not_evidence_that_compute_was_free(engine, plan, repo):
    """A local model bills nothing, so its run counts $0 against dollar caps; but the $0 is labelled ``local``
    everywhere (never ``reported``, never an estimate), the compute it used (tokens, turns, minutes) is recorded,
    and the non-dollar caps still count it and stop new work."""
    engine.config.data["claude"].update(auth="local", model="qwen3-coder")
    engine.runner = LocalFake(NO_COST)
    engine.set_max_parallel(1)
    work = engine.create_task(plan, "Local work", "build",
                              "fake: tokens 40000 3000 qwen3-coder\nfake: write src/l.txt 1\nfake: commit local")
    run(engine.wait_idle())
    assert engine.store.task(work.id).status == Status.DONE

    (r,) = engine.store.runs(task_id=work.id)
    assert r["auth_mode"] == "local" and r["cost_source"] == "local"
    assert r["cost_usd"] == 0.0 and r["reported_usd"] is None                      # not a provider-reported $0
    assert r["estimate_usd"] is None and not r["price_version"]                   # nor priced at someone's rates
    assert (r["input_tokens"], r["output_tokens"]) == (40000, 3000)               # the compute is on record
    assert r["turns"] >= 1 and r["ended_at"] >= r["started_at"]

    # the ledger and the API label the figure local: a $0 that says where it came from, not "it cost nothing"
    for s in (engine.ledger_summary(), _api_ledger(engine)):
        assert s["total_source"] == "local" and s["today_source"] == "local"
        assert s["total_sources"] == {"local": 0.0}
        assert s["unavailable_runs"] == 0
        (row,) = [x for x in s["recent_runs"] if x["task_id"] == work.id]
        assert row["cost_source"] == "local" and row["reported_usd"] is None
        assert "reported" not in {x["cost_source"] for x in s["recent_runs"]}

    # re-pricing never turns local usage into an Anthropic-rates estimate, nor changes its figure
    ledger.recalculate(engine.store)
    (r,) = engine.store.runs(task_id=work.id)
    assert (r["cost_source"], r["cost_usd"], r["estimate_usd"]) == ("local", 0.0, None)

    # the compute counts against the non-dollar caps: the local run's tokens fill a daily token cap
    day = engine.daily_status()
    assert day["used"]["tokens"] == 43000 and day["used"]["turns"] >= 1 and day["used"]["minutes"] > 0
    engine.config.data["limits"]["daily_max_tokens"] = 40000
    nxt = engine.create_task(plan, "Next", "build")
    run(engine.wait_idle())
    assert engine.store.task(nxt.id).status == Status.READY and not engine.store.runs(task_id=nxt.id)
    reason = engine.schedule().reasons[nxt.id]
    assert reason["rule"] == "cap_reached" and reason["detail"]["cap"] == "daily_tokens"

    # beside a billed run, the aggregate is "mixed": the local $0 never makes the total look fully reported
    engine.config.data["limits"]["daily_max_tokens"] = 0
    engine.config.data["claude"].update(auth="api_key", model="")
    engine.runner = FakeBackend()
    billed = engine.create_task(plan, "Billed", "build", "fake: cost 0.2")
    run(engine.wait_idle())
    assert engine.store.task(billed.id).status == Status.DONE
    s = engine.ledger_summary()
    assert s["total_source"] == "mixed" and set(s["total_sources"]) == {"local", "reported"}
    assert s["total_sources"]["local"] == 0.0 and s["total_sources"]["reported"] > 0
