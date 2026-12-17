"""Scoped context, handoffs to fresh sessions, and live questions."""
import asyncio
import json
import sqlite3

from conftest import run

from workgang import context as ctxmod
from workgang.models import InboxType, Status
from workgang.questions import ask_user_question_result, format_answers, normalise
from workgang.store import Store


def plan_of(engine, title="Plan"):
    g = engine.create_goal("Goal " + title, auto_plan=False)
    return engine.create_plan(g.id, title, with_planner=False)


# ---- decision log scoping -------------------------------------------------------------------

def test_briefing_includes_only_relevant_decisions_newest_first(engine, repo):
    p1, p2 = plan_of(engine, "One"), plan_of(engine, "Two")
    a = engine.create_task(p1.id, "A", "grill")
    b = engine.create_task(p1.id, "B", "build", depends_on=[a.id])
    other = engine.create_task(p2.id, "Other", "grill")
    engine.config.data["context"]["decisions_chars"] = 400
    for i in range(6):
        ctxmod.append_decision(repo, a, f"- decision number {i} " + "x" * 80)
    ctxmod.append_decision(repo, other, "- unrelated decision from another plan")
    (repo / ".workgang/context/standing.md").write_text("# Standing\n\n- Always use Python 3.12\n")
    prompt = ctxmod.build_prompt(repo, engine.store, engine.store.task(b.id), engine.config)
    assert "decision number 5" in prompt          # newest kept
    assert "decision number 0" not in prompt      # oldest dropped by the budget
    assert "older related entries omitted" in prompt
    assert "unrelated decision" not in prompt     # other plan, not an ancestor
    assert "Always use Python 3.12" in prompt


def test_cross_plan_ancestor_decisions_are_included(engine, repo):
    p1, p2 = plan_of(engine, "One"), plan_of(engine, "Two")
    a = engine.create_task(p1.id, "A", "grill")
    b = engine.create_task(p2.id, "B", "build", depends_on=[a.id])
    ctxmod.append_decision(repo, a, "- upstream choice: Postgres")
    prompt = ctxmod.build_prompt(repo, engine.store, engine.store.task(b.id), engine.config)
    assert "upstream choice: Postgres" in prompt


def test_claude_md_pointer_is_rewritten(engine, repo):
    text = (repo / "CLAUDE.md").read_text()
    assert ctxmod.CLAUDE_POINTER in text and "shouldn't re-read" in text
    (repo / "CLAUDE.md").write_text("# Mine\n\n" + ctxmod.OLD_POINTERS[0] + "\n")
    engine.init_project()
    text = (repo / "CLAUDE.md").read_text()
    assert ctxmod.OLD_POINTERS[0] not in text and text.count(ctxmod.CLAUDE_POINTER) == 1 and "# Mine" in text


def test_store_migrates_old_schema(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, plan_id TEXT, title TEXT, kind TEXT, status TEXT, body TEXT,"
                " depends_on TEXT, priority INTEGER, estimate REAL, session_id TEXT, outcome TEXT,"
                " fix_attempts INTEGER DEFAULT 0, cost_usd REAL DEFAULT 0, error TEXT DEFAULT '',"
                " taken_over INTEGER DEFAULT 0, pending_message TEXT DEFAULT '', created_at REAL, updated_at REAL)")
    con.execute("INSERT INTO tasks(id,plan_id,title,kind,status,depends_on) VALUES('T1','P1','x','build','ready','[]')")
    con.commit()
    con.close()
    t = Store(db).task("T1")
    assert t.context_tokens == 0 and t.handoffs == 0


# ---- handoffs -------------------------------------------------------------------------------

def test_handoff_after_fix_attempts(engine, repo):
    from workgang.config import Config
    cfg = repo / ".workgang/config.toml"
    cfg.write_text(cfg.read_text().replace("sys.exit(0)", "sys.exit(1)"))
    engine.config = Config.load(repo)
    engine.config.data["questions"]["live_wait_min_attended"] = 0
    p = plan_of(engine)
    t = engine.create_task(p.id, "Breaks", "build")
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.ERROR and task.fix_attempts == 2
    assert task.handoffs == 1                              # second fix attempt ran in a fresh session
    kinds = [e["type"] for e in engine.store.events(t.id)]
    assert "handoff" in kinds
    starts = [e for e in engine.store.events(t.id) if e["type"] == "run_start"]
    assert starts[-1]["data"].get("handoff") is True
    assert "Handoff from the previous session" in starts[-1]["data"]["message"]


def test_handoff_when_context_is_large(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Big", "build", "fake: context 200000\nfake: ask Which way?")

    async def go():
        await engine.wait_idle()
        task = engine.store.task(t.id)
        assert task.context_tokens == 200000 and task.status == Status.NEEDS_INPUT
        assert engine.handoff_reason(task) is None          # no pending message yet
        (item,) = engine.store.inbox()
        await engine.respond(item.id, {"answers": {"q1": "left"}})
        assert "context reached" in engine.handoff_reason(engine.store.task(t.id))
        await engine.wait_idle()

    run(go())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE and task.handoffs == 1
    assert engine.runner.summaries == 1


# ---- live questions -------------------------------------------------------------------------

def _answer_when_asked(engine, response, delay=0.05):
    async def answer():
        for _ in range(200):
            items = [i for i in engine.store.inbox() if i.type == InboxType.QUESTION]
            if items and items[0].id in engine.live_waits:
                await asyncio.sleep(delay)
                await engine.respond(items[0].id, response)
                return items[0]
            await asyncio.sleep(0.02)
        raise AssertionError("no live question appeared")
    return answer


def test_live_answer_continues_without_parking(engine, repo):
    engine.config.data["questions"]["live_wait_min_attended"] = 1
    p = plan_of(engine)
    qs = [{"question": "Which store?", "header": "Store",
           "options": [{"label": "SQLite", "description": "file"}, {"label": "JSON", "description": "text"}]}]
    t = engine.create_task(p.id, "Ask live", "build", f"fake: askuq {json.dumps(qs)}\nfake: write done.txt ok")

    async def go():
        answerer = asyncio.create_task(_answer_when_asked(engine, {"answers": {"q1": "SQLite"}})())
        await engine.wait_idle()
        return await answerer

    item = run(go())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE
    statuses = [e["data"]["to"] for e in engine.store.events(t.id) if e["type"] == "status"]
    assert "needs_input" not in statuses
    assert item.payload["live"] is True and item.payload["questions"][0]["header"] == "Store"
    assert "SQLite" in (repo / ".workgang/context/decisions.md").read_text()


def test_live_wait_times_out_then_parks(engine):
    engine.config.data["questions"]["live_wait_min_attended"] = 0.01   # 0.6 s
    p = plan_of(engine)
    t = engine.create_task(p.id, "Ask", "build", "fake: ask Anyone there?")

    async def go():
        await engine.wait_idle()
        task = engine.store.task(t.id)
        assert task.status == Status.NEEDS_INPUT
        (item,) = engine.store.inbox()
        assert item.payload["live"] is False             # one item, re-used when parked
        await engine.respond(item.id, {"answers": {"q1": "yes"}})
        await engine.wait_idle()

    run(go())
    assert engine.store.task(t.id).status == Status.DONE


def test_unattended_mode_parks_immediately(engine):
    engine.config.data["questions"]["live_wait_min_attended"] = 5
    engine.set_mode("unattended")
    p = plan_of(engine)
    t = engine.create_task(p.id, "Ask", "build", "fake: ask Q?")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.NEEDS_INPUT


# ---- question format ------------------------------------------------------------------------

def test_question_normalisation_and_answers():
    qs = normalise([{"question": "Pick", "header": "H", "options": [{"label": "A", "description": "a"}, "B"],
                     "multiSelect": True}, {"text": "Legacy?", "options": ["yes", "no"], "multi": False}])
    assert qs[0]["options"][1] == {"label": "B", "description": ""} and qs[0]["multiSelect"]
    assert qs[1]["question"] == "Legacy?" and qs[1]["header"] == "Question 2"
    resp = {"answers": {"q1": ["A", "B"], "q2": "my own answer"}}
    out = ask_user_question_result({"questions": ["orig"]}, qs, resp)
    assert out["answers"] == {"Pick": ["A", "B"], "Legacy?": "my own answer"} and out["questions"] == ["orig"]
    free = ask_user_question_result({"questions": []}, qs, {"answers": {}, "text": "Neither, explain more"})
    assert free["response"] == "Neither, explain more" and free["answers"] == {}
    assert "**Pick** — A, B" in format_answers(qs, resp)
