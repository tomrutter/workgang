"""Structured, append-only events (T4): one event per status change, the state.db version and its migration."""
import ast
import json
import sqlite3
from pathlib import Path

import pytest
from conftest import git, run

from workgang import specs, store as store_mod
from workgang.models import ACTORS, TRANSITIONS, Goal, Kind, Mode, Plan, Status, Task
from workgang.store import DB_VERSION, Store

SRC = Path(__file__).resolve().parents[1] / "src" / "workgang"


def plan_of(engine):
    g = engine.create_goal("Ship it", auto_plan=False)
    return engine.create_plan(g.id, "Main plan", with_planner=False)


def status_events(store: Store, task_id: str) -> list[dict]:
    return [e for e in store.events(task_id, limit=100_000) if e["type"] == "status"]


# ---- every legal transition, through the store ----------------------------------------------------------------
def test_every_transition_in_models_records_one_event(tmp_path):
    s = Store(tmp_path / "state.db")
    s.upsert_goal(Goal("G1", "Goal", ""))
    s.upsert_plan(Plan("P1", "G1", "Plan", ""))
    pairs = [(old, new) for old, targets in TRANSITIONS.items() for new in sorted(targets)]
    assert len(pairs) > 40
    for i, (old, new) in enumerate(pairs):
        tid = f"T{i}"
        s.insert_task(Task(id=tid, plan_id="P1", title=f"{old}->{new}", kind=Kind.BUILD, status=old))
        s.set_status(tid, new, actor="user", reason=f"move {old} to {new}", code="test")
        (e,) = status_events(s, tid)
        assert (e["prev_state"], e["new_state"]) == (str(old), str(new))
        assert (e["actor"], e["reason"], e["data"]["code"]) == ("user", f"move {old} to {new}", "test")
        assert (e["plan_id"], e["goal_id"], e["v"]) == ("P1", "G1", 1)
        assert s.task(tid).status == new
    # a same-status write is not a change and records nothing; an illegal one records nothing either
    s.set_status("T0", s.task("T0").status, actor="user", reason="no-op")
    assert len(status_events(s, "T0")) == 1
    done = next(f"T{i}" for i, (_, new) in enumerate(pairs) if new == Status.DONE)
    with pytest.raises(ValueError):
        s.set_status(done, Status.RUNNING, actor="user", reason="illegal")
    assert len(status_events(s, done)) == 1


def test_status_and_its_event_commit_together(tmp_path, monkeypatch):
    s = Store(tmp_path / "state.db")
    s.insert_task(Task(id="T1", plan_id="P1", title="t", kind=Kind.BUILD, status=Status.READY))

    def boom(*a, **k):
        raise sqlite3.OperationalError("disk full")
    monkeypatch.setattr(s, "_insert_event", boom)
    with pytest.raises(sqlite3.OperationalError):
        s.set_status("T1", Status.RUNNING, actor="scheduler", reason="start")
    assert s.task("T1").status == Status.READY, "the status change rolled back with its event"
    monkeypatch.undo()
    with pytest.raises(ValueError, match="actor"):
        s.set_status("T1", Status.RUNNING, actor="robot", reason="start")
    assert s.task("T1").status == Status.READY and status_events(s, "T1") == []
    # insert_task cannot be used to change a status behind update_task's back
    with pytest.raises(ValueError, match="update_task"):
        s.insert_task(Task(id="T1", plan_id="P1", title="t", kind=Kind.BUILD, status=Status.DONE))
    s.set_status("T1", Status.RUNNING, actor="scheduler", reason="start")
    assert [e["new_state"] for e in status_events(s, "T1")] == ["running"]


def test_events_are_append_only(tmp_path):
    s = Store(tmp_path / "state.db")
    s.emit("note", {"text": "hello"}, task_id="T1", actor="agent", reason="shared a note")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        s.db.execute("UPDATE events SET reason='rewritten'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        s.db.execute("DELETE FROM events")
    (e,) = s.events("T1")
    assert (e["actor"], e["reason"], e["data"]) == ("agent", "shared a note", {"text": "hello"})
    # no code path writes to events other than by INSERT, except the one-off backfill in store.py and the user's
    # own `workgang data purge` (datacmd.py, decision T98), which restores the triggers in the same transaction
    for f in SRC.rglob("*.py"):
        text = f.read_text(encoding="utf-8").upper()
        assert "UPDATE EVENTS SET" not in text or f.name in ("store.py", "datacmd.py"), f
        assert "DELETE FROM EVENTS" not in text or f.name == "datacmd.py", f
        assert "INSERT OR REPLACE INTO EVENTS" not in text, f


def test_redactor_hook_is_best_effort(tmp_path):
    s = Store(tmp_path / "state.db")
    s.redactor = lambda v: json.loads(json.dumps(v).replace("hunter2", "[redacted]")) if not isinstance(v, str) \
        else v.replace("hunter2", "[redacted]")
    s.emit("gate", {"output": "password hunter2"}, task_id="T1", reason="saw hunter2")
    (e,) = s.events("T1")
    assert e["data"] == {"output": "password [redacted]"} and e["reason"] == "saw [redacted]"

    def broken(_v):
        raise RuntimeError("redactor bug")
    s.redactor = broken
    s.emit("gate", {"output": "x"}, task_id="T1")
    assert s.events("T1")[-1]["data"] == {"output": "x", "redaction_skipped": True}


# ---- every transition the engine performs goes through update_task, with an actor and a reason -------------
def _status_calls(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            kws = {k.arg for k in node.keywords}
            if node.func.attr == "set_status" or (node.func.attr == "update_task" and "status" in kws):
                yield node, kws


def test_engine_status_changes_all_name_actor_and_reason():
    seen = 0
    for f in SRC.rglob("*.py"):
        if f.name == "store.py":
            continue
        text = f.read_text(encoding="utf-8")
        for node, kws in _status_calls(ast.parse(text)):
            seen += 1
            assert {"actor", "reason"} <= kws, f"{f.name}:{node.lineno} changes a status without actor and reason"
            actor = next(k.value for k in node.keywords if k.arg == "actor")
            if isinstance(actor, ast.Constant):
                assert actor.value in ACTORS, f"{f.name}:{node.lineno}"
        # nothing writes tasks.status with SQL outside the store
        assert "SET STATUS" not in text.upper(), f
    assert seen >= 30


def _audit(engine, performed: set) -> None:
    """Each task's status events chain from its first status to its current one, every step legal and explained."""
    for t in engine.store.tasks():
        evs = status_events(engine.store, t.id)
        for a, b in zip(evs, evs[1:]):
            assert a["new_state"] == b["prev_state"], (t.id, a, b)
        if evs:
            assert evs[-1]["new_state"] == str(t.status), t.id
        for e in evs:
            old, new = Status(e["prev_state"]), Status(e["new_state"])
            assert new in TRANSITIONS[old]
            assert e["actor"] in ACTORS and e["reason"] and e["reason"] != "no reason given", e
            performed.add((old, new))


def test_engine_transitions_are_all_recorded(engine, repo):
    """Drive the engine through its main paths and check that no status change escaped the event record."""
    performed: set = set()
    pushes: list = []
    engine.store.listeners.append(lambda typ, p: pushes.append(p) if typ in ("status", "task") else None)
    p = plan_of(engine)
    ok = engine.create_task(p.id, "Build", "build", "fake: write src/a.txt a\nfake: commit a")
    ask = engine.create_task(p.id, "Ask", "grill", "fake: ask Which?")
    doc = engine.create_task(p.id, "Doc", "review", "fake: review .workgang/reviews/doc.md")
    perm = engine.create_task(p.id, "Perm", "build", "fake: permission make clean")
    flaky = engine.create_task(p.id, "Flaky", "build", "fake: fail boom\nfake: write x.txt ok")
    ext = engine.create_task(p.id, "Ext", "external")
    gone = engine.create_task(p.id, "Gone", "build", depends_on=[ext.id])
    held = engine.create_task(p.id, "Held", "build", "fake: ask Q?")

    async def go():
        await engine.wait_idle()
        for item in engine.store.inbox():
            if item.task_id == ask.id:
                await engine.respond(item.id, {"answers": {"q1": "SQLite"}})
            elif item.task_id == doc.id:
                await engine.respond(item.id, {"verdict": "changes", "text": "More"})
            elif item.task_id == perm.id:
                await engine.respond(item.id, {"decision": "once"})
        await engine.task_action(gone.id, "cancel")
        await engine.task_action(flaky.id, "retry")
        await engine.wait_idle()
        for item in engine.store.inbox():
            if item.task_id == doc.id:
                await engine.respond(item.id, {"verdict": "approve"})
            elif item.task_id == ext.id:
                await engine.respond(item.id, {"note": "here"})
        await engine.takeover_start(held.id)
        await engine.takeover_end(held.id, "done", "by hand")
        await engine.wait_idle()
        for tid in (ok.id, ask.id, doc.id, perm.id, flaky.id, ext.id, held.id):
            assert engine.store.task(tid).status == Status.DONE, tid
        engine.set_mode(Mode.PAUSED)
        await engine.rollback(ok.id)   # reopens ok and everything merged after it
        await engine.task_action(ok.id, "reject")

    run(go())
    _audit(engine, performed)
    assert engine.store.task(gone.id).status == Status.CANCELLED
    assert engine.store.task(ok.id).status == Status.REJECTED
    assert {(Status.RUNNING, Status.NEEDS_INPUT), (Status.RUNNING, Status.ERROR), (Status.ERROR, Status.READY),
            (Status.DONE, Status.READY), (Status.READY, Status.WAITING_EXTERNAL), (Status.WAITING_EXTERNAL, Status.DONE),
            (Status.NEEDS_INPUT, Status.READY),
            (Status.BLOCKED, Status.CANCELLED), (Status.READY, Status.REJECTED)} <= performed
    # every status the UI was told about (task pushes follow each update) matches a recorded change
    last: dict = {}
    for pl in pushes:
        if pl["type"] == "task":
            t = pl["data"]["task"]
            if t["id"] in last and last[t["id"]] != t["status"]:
                assert any(e["prev_state"] == last[t["id"]] and e["new_state"] == t["status"]
                           for e in status_events(engine.store, t["id"])), (t["id"], last[t["id"]], t["status"])
            last[t["id"]] = t["status"]


def test_recover_and_gate_failures_name_their_actor(engine, repo):
    from workgang.config import Config
    p = plan_of(engine)
    t = engine.create_task(p.id, "A", "build")
    engine.refresh()
    engine.store.set_status(t.id, Status.RUNNING, session_id="abc", actor="scheduler", reason="test start")
    engine.recover()
    e = status_events(engine.store, t.id)[-1]
    assert (e["actor"], e["data"]["code"]) == ("system", "restart") and "restarted" in e["reason"]

    (repo / ".workgang/config.toml").write_text(
        (repo / ".workgang/config.toml").read_text().replace('sys.exit(0)', 'sys.exit(1)'))
    engine.config = Config.load(repo)
    b = engine.create_task(p.id, "Breaks", "build")
    run(engine.wait_idle())
    evs = status_events(engine.store, b.id)
    fixes = [e for e in evs if e["data"].get("code") == "gate_failed"]
    assert len(fixes) == 2 and all(e["actor"] == "ci" and "stage 'gate'" in e["reason"] for e in fixes)
    assert (evs[-1]["new_state"], evs[-1]["actor"], evs[-1]["data"]["code"]) == ("error", "ci", "error")
    assert evs[-1]["reason"].startswith("merge gate failed at gate")
    _audit(engine, set())


# ---- state.db version and the in-place migration ---------------------------------------------------------------
# The layout Workgang 0.1.0 created (its store.SCHEMA, plus the runs.model column its migrations added).
SCHEMA_0_1_0 = """
CREATE TABLE goals (id TEXT PRIMARY KEY, title TEXT, body TEXT);
CREATE TABLE plans (id TEXT PRIMARY KEY, goal_id TEXT, title TEXT, body TEXT, priority INTEGER DEFAULT 0,
  scope TEXT DEFAULT '[]');
CREATE TABLE tasks (
  id TEXT PRIMARY KEY, plan_id TEXT, title TEXT, kind TEXT, status TEXT, body TEXT,
  depends_on TEXT, priority INTEGER, estimate REAL, session_id TEXT, outcome TEXT,
  fix_attempts INTEGER DEFAULT 0, cost_usd REAL DEFAULT 0, error TEXT DEFAULT '',
  taken_over INTEGER DEFAULT 0, pending_message TEXT DEFAULT '',
  created_at REAL, updated_at REAL, context_tokens INTEGER DEFAULT 0, handoffs INTEGER DEFAULT 0,
  scope TEXT DEFAULT '[]', model TEXT DEFAULT '', effort TEXT DEFAULT '', agent TEXT DEFAULT '',
  tier INTEGER DEFAULT 0, pr_number INTEGER DEFAULT 0, pr_url TEXT DEFAULT ''
);
CREATE TABLE inbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, type TEXT, payload TEXT,
  open INTEGER DEFAULT 1, response TEXT, created_at REAL, resolved_at REAL
);
CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, type TEXT, data TEXT, ts REAL);
CREATE INDEX events_task ON events(task_id, id);
CREATE TABLE comments (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, quote TEXT, body TEXT, ts REAL, resolved INTEGER DEFAULT 0
);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE spend (day TEXT, task_id TEXT, usd REAL);
CREATE TABLE counters (name TEXT PRIMARY KEY, value INTEGER);
CREATE TABLE runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, session_id TEXT, mode TEXT, kind TEXT,
  started_at REAL, ended_at REAL, cost_usd REAL DEFAULT 0, turns INTEGER DEFAULT 0,
  context_tokens INTEGER DEFAULT 0, budget_usd REAL, result TEXT DEFAULT 'running', handoff INTEGER DEFAULT 0,
  model TEXT DEFAULT ''
);
CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, plan_id TEXT, kind TEXT, text TEXT, ts REAL);
CREATE TABLE commits (
  sha TEXT PRIMARY KEY, task_id TEXT, kind TEXT, subject TEXT, author TEXT, authored_at REAL,
  landed_at REAL, files TEXT, added INTEGER, deleted INTEGER, areas TEXT, merge_of TEXT
);
"""


def make_0_1_0_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA_0_1_0)
    con.execute("INSERT INTO goals VALUES('G1','Goal','')")
    con.execute("INSERT INTO plans(id,goal_id,title,body) VALUES('P1','G1','Plan','')")
    con.execute("INSERT INTO tasks(id,plan_id,title,kind,status,body,depends_on,priority,estimate,created_at,"
                "updated_at) VALUES('T1','P1','Old task','build','done','','[]',0,1,1,1)")
    con.execute("INSERT INTO events(task_id,type,data,ts) VALUES('T1','status',?,1)",
                (json.dumps({"from": "merging", "to": "done", "title": "Old task"}),))
    con.execute("INSERT INTO events(task_id,type,data,ts) VALUES('T1','assistant',?,2)", (json.dumps({"text": "hi"}),))
    con.commit()
    assert con.execute("PRAGMA user_version").fetchone()[0] == 0
    con.close()


def columns(con, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def test_a_0_1_0_state_db_opens_and_gains_the_new_columns(repo):
    path = repo / ".workgang" / "state.db"
    make_0_1_0_db(path)
    before = path.read_bytes()

    s = Store(path)

    assert s.migrated_from == 0
    assert s.db.execute("PRAGMA user_version").fetchone()[0] == DB_VERSION >= 2
    assert {c for c, _ in store_mod.EVENT_COLUMNS} <= columns(s.db, "events")
    assert {"deadline", "acceptance"} <= columns(s.db, "tasks") and "link_group" in columns(s.db, "inbox")
    # the backup is the untouched 0.1.0 database, in the git directory
    assert s.backup_path is not None and s.backup_path.parent == (repo / ".git" / "workgang-backups").resolve()
    old = sqlite3.connect(s.backup_path)
    assert old.execute("PRAGMA user_version").fetchone()[0] == 0 and "actor" not in columns(old, "events")
    old.close()
    assert path.read_bytes() != before
    # old rows keep their data, are marked legacy and backfilled
    status, chat = s.events("T1")
    assert (status["v"], status["prev_state"], status["new_state"], status["plan_id"]) == (0, "merging", "done", "P1")
    assert status["reason"] == "recorded before events were structured" and status["actor"] == "system"
    assert (chat["v"], chat["data"], chat["prev_state"]) == (0, {"text": "hi"}, "")
    assert s.task("T1").status == Status.DONE and s.task("T1").deadline == ""
    # new events are structured, old ones stay immutable
    s.set_status("T1", Status.READY, actor="user", reason="reopen")
    assert status_events(s, "T1")[-1]["v"] == 1
    with pytest.raises(sqlite3.DatabaseError):
        s.db.execute("UPDATE events SET v = 1")
    s.db.close()

    # opening again changes nothing and takes no new backup
    s2 = Store(path)
    assert s2.migrated_from is None and s2.backup_path is None
    assert len(s2.events("T1")) == 3
    s2.db.close()
    assert len(list((repo / ".git" / "workgang-backups").iterdir())) == 1
    assert git(repo, "status", "--porcelain", "-uno") == ""


def test_upgraded_0_2_db_at_user_version_1_is_migrated(tmp_path):
    path = tmp_path / "state.db"
    make_0_1_0_db(path)
    con = sqlite3.connect(path)
    con.execute("PRAGMA user_version = 1")   # what `workgang upgrade` wrote for file schema 1 in 0.2.0
    con.close()
    s = Store(path)
    assert s.migrated_from == 1 and s.db.execute("PRAGMA user_version").fetchone()[0] == DB_VERSION
    assert "deadline" in columns(s.db, "tasks") and "actor" in columns(s.db, "events")
    assert s.backup_path is not None and s.backup_path.parent == tmp_path   # not in a git repo: beside it


def test_new_database_starts_at_the_current_version_without_a_backup(tmp_path):
    s = Store(tmp_path / "state.db")
    assert s.db.execute("PRAGMA user_version").fetchone()[0] == DB_VERSION
    assert s.backup_path is None and s.migrated_from is None
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("state-v")]
    m = Store(":memory:")
    assert m.db.execute("PRAGMA user_version").fetchone()[0] == DB_VERSION


def test_newer_database_is_refused(tmp_path):
    path = tmp_path / "state.db"
    Store(path).db.close()
    con = sqlite3.connect(path)
    con.execute(f"PRAGMA user_version = {DB_VERSION + 1}")
    con.close()
    with pytest.raises(specs.SchemaError, match=f"database version {DB_VERSION + 1}"):
        Store(path)


def test_failed_migration_leaves_the_database_unchanged(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    make_0_1_0_db(path)

    def boom(con):
        con.execute("ALTER TABLE events ADD COLUMN v INTEGER DEFAULT 0")
        raise RuntimeError("migration bug")
    monkeypatch.setattr(store_mod, "DB_MIGRATIONS", [store_mod.DB_MIGRATIONS[0], ("boom", boom)])
    with pytest.raises(RuntimeError):
        Store(path)
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == 0
    assert "v" not in columns(con, "events") and "deadline" not in columns(con, "tasks")
    con.close()
