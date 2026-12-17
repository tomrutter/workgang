"""SQLite store for runtime state. Specs (titles, bodies, deps) are mirrored from files in the repo."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .models import Goal, InboxItem, InboxType, Kind, Plan, Status, Task, check_transition

SCHEMA = """
CREATE TABLE IF NOT EXISTS goals (id TEXT PRIMARY KEY, title TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS plans (id TEXT PRIMARY KEY, goal_id TEXT, title TEXT, body TEXT, priority INTEGER DEFAULT 0,
  scope TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, plan_id TEXT, title TEXT, kind TEXT, status TEXT, body TEXT,
  depends_on TEXT, priority INTEGER, estimate REAL, session_id TEXT, outcome TEXT,
  fix_attempts INTEGER DEFAULT 0, cost_usd REAL DEFAULT 0, error TEXT DEFAULT '',
  taken_over INTEGER DEFAULT 0, pending_message TEXT DEFAULT '',
  created_at REAL, updated_at REAL, context_tokens INTEGER DEFAULT 0, handoffs INTEGER DEFAULT 0,
  scope TEXT DEFAULT '[]', model TEXT DEFAULT '', effort TEXT DEFAULT '', agent TEXT DEFAULT '',
  tier INTEGER DEFAULT 0, pr_number INTEGER DEFAULT 0, pr_url TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS inbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, type TEXT, payload TEXT,
  open INTEGER DEFAULT 1, response TEXT, created_at REAL, resolved_at REAL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, type TEXT, data TEXT, ts REAL
);
CREATE INDEX IF NOT EXISTS events_task ON events(task_id, id);
CREATE TABLE IF NOT EXISTS comments (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, quote TEXT, body TEXT, ts REAL, resolved INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS spend (day TEXT, task_id TEXT, usd REAL);
CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value INTEGER);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, session_id TEXT, mode TEXT, kind TEXT,
  started_at REAL, ended_at REAL, cost_usd REAL DEFAULT 0, turns INTEGER DEFAULT 0,
  context_tokens INTEGER DEFAULT 0, budget_usd REAL, result TEXT DEFAULT 'running', handoff INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS runs_started ON runs(started_at);
CREATE TABLE IF NOT EXISTS notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, plan_id TEXT, kind TEXT, text TEXT, ts REAL
);
CREATE TABLE IF NOT EXISTS commits (
  sha TEXT PRIMARY KEY, task_id TEXT, kind TEXT, subject TEXT, author TEXT, authored_at REAL,
  landed_at REAL, files TEXT, added INTEGER, deleted INTEGER, areas TEXT, merge_of TEXT
);
CREATE INDEX IF NOT EXISTS commits_landed ON commits(landed_at);
"""

TASK_COLS = ["id", "plan_id", "title", "kind", "status", "body", "depends_on", "priority", "estimate",
             "session_id", "outcome", "fix_attempts", "cost_usd", "error", "taken_over",
             "pending_message", "created_at", "updated_at", "context_tokens", "handoffs", "scope", "model", "effort", "agent", "tier", "pr_number", "pr_url", "deadline"]

# columns added after the first release: (name, DDL) applied with ALTER TABLE when missing
MIGRATIONS = [("context_tokens", "INTEGER DEFAULT 0"), ("handoffs", "INTEGER DEFAULT 0"), ("scope", "TEXT DEFAULT '[]'"),
              ("model", "TEXT DEFAULT ''"), ("effort", "TEXT DEFAULT ''"), ("agent", "TEXT DEFAULT ''"),
              ("tier", "INTEGER DEFAULT 0"), ("pr_number", "INTEGER DEFAULT 0"), ("pr_url", "TEXT DEFAULT ''"),
              ("deadline", "TEXT DEFAULT ''")]
PLAN_MIGRATIONS = [("scope", "TEXT DEFAULT '[]'")]
RUN_MIGRATIONS = [("model", "TEXT DEFAULT ''")]
# link_group: inbox items the user linked as related or duplicate share a group id (the group's smallest
# item id); 0 = not linked
INBOX_MIGRATIONS = [("link_group", "INTEGER DEFAULT 0")]


def _row_to_task(r: sqlite3.Row) -> Task:
    return Task(
        id=r["id"], plan_id=r["plan_id"], title=r["title"], kind=Kind(r["kind"]),
        status=Status(r["status"]), body=r["body"] or "", depends_on=json.loads(r["depends_on"] or "[]"),
        priority=r["priority"] or 0, estimate=r["estimate"] or 1.0, session_id=r["session_id"],
        outcome=r["outcome"] or "", fix_attempts=r["fix_attempts"] or 0, cost_usd=r["cost_usd"] or 0.0,
        error=r["error"] or "", taken_over=bool(r["taken_over"]), pending_message=r["pending_message"] or "",
        created_at=r["created_at"] or 0, updated_at=r["updated_at"] or 0,
        context_tokens=r["context_tokens"] or 0, handoffs=r["handoffs"] or 0,
        scope=json.loads(r["scope"] or "[]"), model=r["model"] or "", effort=r["effort"] or "",
        agent=r["agent"] or "", tier=r["tier"] or 0, pr_number=r["pr_number"] or 0, pr_url=r["pr_url"] or "",
        deadline=r["deadline"] or "",
    )


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(tasks)")}
        for col, ddl in MIGRATIONS:
            if col not in have:
                self.db.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(plans)")}
        for col, ddl in PLAN_MIGRATIONS:
            if col not in have:
                self.db.execute(f"ALTER TABLE plans ADD COLUMN {col} {ddl}")
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(runs)")}
        for col, ddl in RUN_MIGRATIONS:
            if col not in have:
                self.db.execute(f"ALTER TABLE runs ADD COLUMN {col} {ddl}")
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(inbox)")}
        for col, ddl in INBOX_MIGRATIONS:
            if col not in have:
                self.db.execute(f"ALTER TABLE inbox ADD COLUMN {col} {ddl}")
        self.listeners: list[Callable[[str, dict[str, Any]], None]] = []

    # ---- events -------------------------------------------------------------------------------
    def emit(self, type_: str, data: dict[str, Any], task_id: str | None = None, persist: bool = True) -> None:
        ts = time.time()
        if persist:
            with self._lock:
                self.db.execute("INSERT INTO events(task_id,type,data,ts) VALUES(?,?,?,?)",
                                (task_id, type_, json.dumps(data, default=str), ts))
        payload = {"type": type_, "task_id": task_id, "data": data, "ts": ts}
        for fn in list(self.listeners):
            try:
                fn(type_, payload)
            except Exception:  # listeners must never break the engine
                pass

    def events(self, task_id: str, after: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM (SELECT * FROM events WHERE task_id=? AND id>? ORDER BY id DESC LIMIT ?) ORDER BY id",
                (task_id, after, limit)).fetchall()
        return [{"id": r["id"], "type": r["type"], "data": json.loads(r["data"]), "ts": r["ts"]} for r in rows]

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM events WHERE type IN ('status','merged','inbox','error') ORDER BY id DESC LIMIT ?",
                (limit,)).fetchall()
        return [{"id": r["id"], "task_id": r["task_id"], "type": r["type"], "data": json.loads(r["data"]),
                 "ts": r["ts"]} for r in rows]

    # ---- ids ----------------------------------------------------------------------------------
    def next_id(self, prefix: str) -> str:
        with self._lock:
            row = self.db.execute("SELECT value FROM counters WHERE name=?", (prefix,)).fetchone()
            n = (row["value"] if row else 0) + 1
            self.db.execute("INSERT OR REPLACE INTO counters(name,value) VALUES(?,?)", (prefix, n))
        return f"{prefix}{n}"

    def bump_counter_to(self, prefix: str, n: int) -> None:
        with self._lock:
            row = self.db.execute("SELECT value FROM counters WHERE name=?", (prefix,)).fetchone()
            if not row or row["value"] < n:
                self.db.execute("INSERT OR REPLACE INTO counters(name,value) VALUES(?,?)", (prefix, n))

    # ---- settings -----------------------------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, json.dumps(value)))
        self.emit("settings", {key: value}, persist=False)

    # ---- goals & plans ------------------------------------------------------------------------
    def upsert_goal(self, g: Goal) -> Goal:
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO goals(id,title,body) VALUES(?,?,?)", (g.id, g.title, g.body))
        return g

    def goals(self) -> list[Goal]:
        with self._lock:
            return [Goal(r["id"], r["title"], r["body"] or "") for r in self.db.execute("SELECT * FROM goals")]

    def upsert_plan(self, p: Plan) -> Plan:
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO plans(id,goal_id,title,body,priority,scope) VALUES(?,?,?,?,?,?)",
                            (p.id, p.goal_id, p.title, p.body, p.priority, json.dumps(p.scope)))
        return p

    def plans(self) -> list[Plan]:
        with self._lock:
            return [Plan(r["id"], r["goal_id"], r["title"], r["body"] or "", r["priority"] or 0,
                         json.loads(r["scope"] or "[]"))
                    for r in self.db.execute("SELECT * FROM plans")]

    def plan(self, plan_id: str) -> Plan | None:
        return next((p for p in self.plans() if p.id == plan_id), None)

    # ---- tasks --------------------------------------------------------------------------------
    def insert_task(self, t: Task) -> Task:
        now = time.time()
        t.created_at = t.created_at or now
        t.updated_at = now
        vals = t.to_dict()
        vals["depends_on"] = json.dumps(t.depends_on)
        vals["scope"] = json.dumps(t.scope)
        vals["taken_over"] = int(t.taken_over)
        with self._lock:
            self.db.execute(f"INSERT OR REPLACE INTO tasks({','.join(TASK_COLS)}) VALUES({','.join('?' * len(TASK_COLS))})",
                            [vals[c] for c in TASK_COLS])
        self.emit("task", {"task": t.to_dict()}, task_id=t.id, persist=False)
        return t

    def task(self, task_id: str) -> Task | None:
        with self._lock:
            r = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return _row_to_task(r) if r else None

    def tasks(self, plan_id: str | None = None) -> list[Task]:
        with self._lock:
            if plan_id:
                rows = self.db.execute("SELECT * FROM tasks WHERE plan_id=? ORDER BY created_at", (plan_id,)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM tasks ORDER BY created_at").fetchall()
        return [_row_to_task(r) for r in rows]

    def update_task(self, task_id: str, **fields: Any) -> Task:
        t = self.task(task_id)
        if t is None:
            raise KeyError(task_id)
        if "status" in fields:
            new = Status(fields["status"])
            check_transition(t.status, new)
            fields["status"] = str(new)
        if "depends_on" in fields:
            fields["depends_on"] = json.dumps(fields["depends_on"])
        if "scope" in fields:
            fields["scope"] = json.dumps(list(fields["scope"] or []))
        if "kind" in fields:
            fields["kind"] = str(Kind(fields["kind"]))
        if "taken_over" in fields:
            fields["taken_over"] = int(bool(fields["taken_over"]))
        fields["updated_at"] = time.time()
        cols = ",".join(f"{k}=?" for k in fields)
        with self._lock:
            self.db.execute(f"UPDATE tasks SET {cols} WHERE id=?", [*fields.values(), task_id])
        new_t = self.task(task_id)
        assert new_t is not None
        if "status" in fields and t.status != new_t.status:
            self.emit("status", {"from": str(t.status), "to": str(new_t.status), "title": new_t.title},
                      task_id=task_id)
        self.emit("task", {"task": new_t.to_dict()}, task_id=task_id, persist=False)
        return new_t

    def set_status(self, task_id: str, status: Status, **extra: Any) -> Task:
        return self.update_task(task_id, status=status, **extra)

    # ---- inbox --------------------------------------------------------------------------------
    def add_inbox(self, task_id: str, type_: InboxType, payload: dict[str, Any]) -> InboxItem:
        now = time.time()
        with self._lock:
            cur = self.db.execute("INSERT INTO inbox(task_id,type,payload,open,created_at) VALUES(?,?,?,1,?)",
                                  (task_id, str(type_), json.dumps(payload), now))
            item_id = cur.lastrowid
        item = InboxItem(int(item_id), task_id, type_, payload, True, None, now)
        self.emit("inbox", {"item": item.to_dict(), "new": True}, task_id=task_id)
        return item

    def _row_to_inbox(self, r: sqlite3.Row) -> InboxItem:
        return InboxItem(r["id"], r["task_id"], InboxType(r["type"]), json.loads(r["payload"]), bool(r["open"]),
                         json.loads(r["response"]) if r["response"] else None, r["created_at"], r["resolved_at"])

    def inbox(self, open_only: bool = True, task_id: str | None = None) -> list[InboxItem]:
        q = "SELECT * FROM inbox WHERE 1=1"
        args: list[Any] = []
        if open_only:
            q += " AND open=1"
        if task_id:
            q += " AND task_id=?"
            args.append(task_id)
        with self._lock:
            rows = self.db.execute(q + " ORDER BY id", args).fetchall()
        return [self._row_to_inbox(r) for r in rows]

    def inbox_item(self, item_id: int) -> InboxItem | None:
        with self._lock:
            r = self.db.execute("SELECT * FROM inbox WHERE id=?", (item_id,)).fetchone()
        return self._row_to_inbox(r) if r else None

    def update_inbox_payload(self, item_id: int, **changes: Any) -> InboxItem:
        item = self.inbox_item(item_id)
        assert item is not None
        payload = {**item.payload, **changes}
        with self._lock:
            self.db.execute("UPDATE inbox SET payload=? WHERE id=?", (json.dumps(payload), item_id))
        item = self.inbox_item(item_id)
        assert item is not None
        self.emit("inbox", {"item": item.to_dict(), "new": False}, task_id=item.task_id)
        return item

    def resolve_inbox(self, item_id: int, response: dict[str, Any]) -> InboxItem:
        with self._lock:
            self.db.execute("UPDATE inbox SET open=0, response=?, resolved_at=? WHERE id=?",
                            (json.dumps(response), time.time(), item_id))
        item = self.inbox_item(item_id)
        assert item is not None
        self.emit("inbox", {"item": item.to_dict(), "new": False}, task_id=item.task_id)
        return item

    def close_inbox_for(self, task_id: str, reason: str = "superseded") -> None:
        for it in self.inbox(task_id=task_id):
            self.resolve_inbox(it.id, {"closed": reason})

    # ---- inbox links (related or duplicate items, linked by the user) ---------------------------
    def link_inbox(self, item_ids: list[int]) -> list[int]:
        """Link items into one group (merging any groups they are already in); returns the group's items.
        Links only record that items belong together: nothing is answered or closed."""
        ids = sorted({int(i) for i in item_ids})
        if len(ids) < 2:
            raise ValueError("link at least two inbox items")
        marks = ",".join("?" * len(ids))
        with self._lock:
            rows = self.db.execute(f"SELECT id, link_group FROM inbox WHERE id IN ({marks})", ids).fetchall()
            missing = set(ids) - {r["id"] for r in rows}
            if missing:
                raise KeyError(f"no inbox item {', '.join(str(m) for m in sorted(missing))}")
            groups = sorted({r["link_group"] for r in rows if r["link_group"]})
            members = set(ids)
            if groups:
                gm = ",".join("?" * len(groups))
                members |= {r["id"] for r in self.db.execute(
                    f"SELECT id FROM inbox WHERE link_group IN ({gm})", groups)}
            group = min(members)
            mm = ",".join("?" * len(members))
            self.db.execute(f"UPDATE inbox SET link_group=? WHERE id IN ({mm})", [group, *sorted(members)])
        self.emit("inbox_links", {"group": group, "items": sorted(members)})
        return sorted(members)

    def unlink_inbox(self, item_id: int) -> list[int]:
        """Take one item out of its group; a group left with one item dissolves. Returns the rest of the group."""
        with self._lock:
            r = self.db.execute("SELECT link_group FROM inbox WHERE id=?", (item_id,)).fetchone()
            if r is None:
                raise KeyError(f"no inbox item {item_id}")
            old = r["link_group"]
            if not old:
                return []
            self.db.execute("UPDATE inbox SET link_group=0 WHERE id=?", (item_id,))
            rest = [x["id"] for x in self.db.execute("SELECT id FROM inbox WHERE link_group=? ORDER BY id", (old,))]
            if len(rest) <= 1:
                self.db.execute("UPDATE inbox SET link_group=0 WHERE link_group=?", (old,))
                rest = []
            elif old not in rest:   # keep the group id equal to its smallest member
                self.db.execute("UPDATE inbox SET link_group=? WHERE link_group=?", (min(rest), old))
        self.emit("inbox_links", {"group": min(rest) if rest else 0, "items": rest, "unlinked": item_id})
        return rest

    def inbox_link_groups(self) -> dict[int, int]:
        """Item id -> link group id, for every linked item (open or resolved)."""
        with self._lock:
            rows = self.db.execute("SELECT id, link_group FROM inbox WHERE link_group != 0").fetchall()
        return {r["id"]: r["link_group"] for r in rows}

    def linked_inbox(self, item_id: int, open_only: bool = False) -> list[InboxItem]:
        """The other items in ``item_id``'s link group, oldest first (for "answer once, apply to linked items")."""
        with self._lock:
            r = self.db.execute("SELECT link_group FROM inbox WHERE id=?", (item_id,)).fetchone()
            if r is None or not r["link_group"]:
                return []
            q = "SELECT * FROM inbox WHERE link_group=? AND id!=?" + (" AND open=1" if open_only else "")
            rows = self.db.execute(q + " ORDER BY id", (r["link_group"], item_id)).fetchall()
        return [self._row_to_inbox(x) for x in rows]

    # ---- review comments ----------------------------------------------------------------------
    def add_comment(self, task_id: str, body: str, quote: str = "") -> dict[str, Any]:
        with self._lock:
            cur = self.db.execute("INSERT INTO comments(task_id,quote,body,ts) VALUES(?,?,?,?)",
                                  (task_id, quote, body, time.time()))
        c = {"id": cur.lastrowid, "task_id": task_id, "quote": quote, "body": body, "resolved": False}
        self.emit("comment", c, task_id=task_id)
        return c

    def comments(self, task_id: str, open_only: bool = False) -> list[dict[str, Any]]:
        q = "SELECT * FROM comments WHERE task_id=?" + (" AND resolved=0" if open_only else "")
        with self._lock:
            rows = self.db.execute(q + " ORDER BY id", (task_id,)).fetchall()
        return [{"id": r["id"], "quote": r["quote"], "body": r["body"], "ts": r["ts"],
                 "resolved": bool(r["resolved"])} for r in rows]

    def resolve_comments(self, task_id: str) -> None:
        with self._lock:
            self.db.execute("UPDATE comments SET resolved=1 WHERE task_id=?", (task_id,))

    # ---- session ledger -----------------------------------------------------------------------
    def start_run(self, task_id: str, session_id: str | None, mode: str, kind: str, budget_usd: float | None,
                  handoff: bool = False, model: str = "") -> int:
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO runs(task_id,session_id,mode,kind,started_at,budget_usd,handoff,model) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (task_id, session_id, mode, kind, time.time(), budget_usd, int(handoff), model))
        return int(cur.lastrowid)

    # ---- shared notes -------------------------------------------------------------------------
    def add_note(self, task_id: str, plan_id: str, kind: str, text: str) -> dict[str, Any]:
        ts = time.time()
        with self._lock:
            cur = self.db.execute("INSERT INTO notes(task_id,plan_id,kind,text,ts) VALUES(?,?,?,?,?)",
                                  (task_id, plan_id, kind, text, ts))
        note = {"id": int(cur.lastrowid), "task_id": task_id, "plan_id": plan_id, "kind": kind, "text": text,
                "ts": ts}
        self.emit("note", note, task_id=task_id)
        return note

    def notes(self, task_id: str | None = None, plan_id: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM notes WHERE 1=1", []
        if task_id:
            q += " AND task_id=?"
            args.append(task_id)
        if plan_id:
            q += " AND plan_id=?"
            args.append(plan_id)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self.db.execute(q, args).fetchall()
        return [dict(r) for r in reversed(rows)]

    def end_run(self, run_id: int, **fields: Any) -> None:
        fields["ended_at"] = time.time()
        cols = ",".join(f"{k}=?" for k in fields)
        with self._lock:
            self.db.execute(f"UPDATE runs SET {cols} WHERE id=?", [*fields.values(), run_id])
        self.emit("run", {"run_id": run_id, **fields}, persist=False)

    def runs(self, limit: int = 200, since: float = 0.0, mode: str | None = None,
             task_id: str | None = None) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM runs WHERE started_at >= ?", [since]
        if mode:
            q += " AND mode=?"
            args.append(mode)
        if task_id:
            q += " AND task_id=?"
            args.append(task_id)
        with self._lock:
            rows = self.db.execute(q + " ORDER BY id DESC LIMIT ?", [*args, limit]).fetchall()
        return [dict(r) for r in rows]

    def window_usage(self, mode: str, since: float) -> dict[str, Any]:
        with self._lock:
            r = self.db.execute("SELECT COUNT(DISTINCT task_id) n, COALESCE(SUM(cost_usd),0) usd FROM runs "
                                "WHERE mode=? AND started_at>=?", (mode, since)).fetchone()
        return {"tasks": int(r["n"]), "usd": float(r["usd"])}

    # ---- commit ledger ------------------------------------------------------------------------
    def add_commit(self, c: dict[str, Any]) -> None:
        with self._lock:
            self.db.execute(
                "INSERT OR REPLACE INTO commits(sha,task_id,kind,subject,author,authored_at,landed_at,files,added,"
                "deleted,areas,merge_of) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (c["sha"], c.get("task_id"), c.get("kind", "task"), c.get("subject", ""), c.get("author", ""),
                 c.get("authored_at"), c.get("landed_at", time.time()), json.dumps(c.get("files", [])),
                 c.get("added", 0), c.get("deleted", 0), json.dumps(c.get("areas", {})), c.get("merge_of")))

    def commits(self, limit: int = 300, task_id: str | None = None) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM commits", []
        if task_id:
            q += " WHERE task_id=?"
            args.append(task_id)
        with self._lock:
            rows = self.db.execute(q + " ORDER BY landed_at DESC, authored_at DESC LIMIT ?", [*args, limit]).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["files"] = json.loads(d["files"] or "[]")
            d["areas"] = json.loads(d["areas"] or "{}")
            out.append(d)
        return out

    # ---- spend --------------------------------------------------------------------------------
    def add_spend(self, task_id: str, usd: float) -> None:
        if not usd:
            return
        day = time.strftime("%Y-%m-%d")
        with self._lock:
            self.db.execute("INSERT INTO spend(day,task_id,usd) VALUES(?,?,?)", (day, task_id, usd))
            self.db.execute("UPDATE tasks SET cost_usd = cost_usd + ? WHERE id=?", (usd, task_id))

    def spend_today(self) -> float:
        day = time.strftime("%Y-%m-%d")
        with self._lock:
            r = self.db.execute("SELECT COALESCE(SUM(usd),0) s FROM spend WHERE day=?", (day,)).fetchone()
        return float(r["s"])

    def spend_total(self) -> float:
        with self._lock:
            r = self.db.execute("SELECT COALESCE(SUM(usd),0) s FROM spend").fetchone()
        return float(r["s"])
