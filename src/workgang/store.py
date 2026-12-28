"""SQLite store for runtime state. Specs (titles, bodies, deps) are mirrored from files in the repo."""
from __future__ import annotations

import datetime as _dt
import json
import random
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .permissions import Grant
from .models import (ACTORS, REASON_MAX, Goal, InboxItem, InboxType, Kind, Plan, Status, Task, check_transition,
                     normalise_actuals, normalise_sizing)
from .specs import SchemaError

# state.db's own layout version, kept in SQLite's ``user_version``. It is separate from the ``.workgang/`` file
# SCHEMA_VERSION (decision T2/1A): ``Store`` migrates an older database in place when it opens it, after copying
# it to ``<git dir>/workgang-backups/``. ``user_version`` 0 or 1 is the 0.1/0.2 layout (1 was written by
# ``workgang upgrade`` for file schema 1), with any subset of the ad-hoc columns below.
DB_VERSION = 10
EVENT_V = 1   # the structured event record; ``v = 0`` marks rows written before it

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
             "pending_message", "created_at", "updated_at", "context_tokens", "handoffs", "scope", "model", "effort", "agent", "tier", "pr_number", "pr_url", "deadline", "acceptance",
             "produces", "consumes", "sizing", "actuals"]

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

EVENT_COLUMNS = [("v", "INTEGER DEFAULT 0"), ("goal_id", "TEXT DEFAULT ''"), ("plan_id", "TEXT DEFAULT ''"),
                 ("session_id", "TEXT DEFAULT ''"), ("run_id", "INTEGER DEFAULT 0"),
                 ("prev_state", "TEXT DEFAULT ''"), ("new_state", "TEXT DEFAULT ''"),
                 ("actor", "TEXT DEFAULT 'system'"), ("reason", "TEXT DEFAULT ''"),
                 ("commit_sha", "TEXT DEFAULT ''"), ("op_id", "TEXT DEFAULT ''")]


def _add_missing_columns(con: sqlite3.Connection, table: str, cols: list[tuple[str, str]]) -> None:
    have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    for col, ddl in cols:
        if col not in have:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def _db_migration_1(con: sqlite3.Connection) -> None:
    """0.1/0.2 -> 1: the columns earlier releases added ad hoc, each only if it is missing."""
    _add_missing_columns(con, "tasks", MIGRATIONS)
    _add_missing_columns(con, "plans", PLAN_MIGRATIONS)
    _add_missing_columns(con, "runs", RUN_MIGRATIONS)
    _add_missing_columns(con, "inbox", INBOX_MIGRATIONS)


def _has_json1(con: sqlite3.Connection) -> bool:
    try:
        return con.execute("SELECT json_extract('{\"a\": 1}', '$.a')").fetchone()[0] == 1
    except sqlite3.OperationalError:
        return False


def _db_migration_2(con: sqlite3.Connection) -> None:
    """1 -> 2: events become structured (T2 design, section 6) and append-only."""
    _add_missing_columns(con, "events", EVENT_COLUMNS)
    # one-off backfill, before the triggers exist (skipped if this SQLite lacks JSON functions)
    if _has_json1(con):
        con.execute("UPDATE events SET prev_state = COALESCE(json_extract(data, '$.from'), ''), "
                    "new_state = COALESCE(json_extract(data, '$.to'), ''), "
                    "reason = 'recorded before events were structured' "
                    "WHERE type = 'status' AND v = 0 AND json_valid(data)")
    con.execute("UPDATE events SET plan_id = COALESCE((SELECT plan_id FROM tasks WHERE tasks.id = events.task_id), '') "
                "WHERE v = 0")
    con.execute("CREATE INDEX IF NOT EXISTS events_op ON events(op_id, id)")
    con.execute("CREATE INDEX IF NOT EXISTS events_ts ON events(ts)")
    con.execute("CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events "
                "BEGIN SELECT RAISE(ABORT, 'events are append-only'); END")
    con.execute("CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events "
                "BEGIN SELECT RAISE(ABORT, 'events are append-only'); END")


def _db_migration_3(con: sqlite3.Connection) -> None:
    """2 -> 3: tasks keep their acceptance checks (T14), as a JSON list in canonical form."""
    _add_missing_columns(con, "tasks", [("acceptance", "TEXT DEFAULT '[]'")])


# Merge operations (T6; design .workgang/reviews/T2.md, section 6). One row per attempt to land one candidate; the
# SHAs are written before (intent) and after (observed) each git mutation, so a restart can tell what happened.
MERGE_OP_COLS = ["id", "task_id", "kind", "state", "land_mode", "attempt", "main_moves", "base_sha",
                 "branch_sha_before", "branch_sha", "onto_sha", "rebased_sha", "expected_old", "validated_sha",
                 "gate_digest", "rollback_tag", "landed_sha", "checkout_synced", "finish_sha", "remote_sha_before",
                 "pr_number", "pr_merge_sha", "error_class", "error", "cancel_requested", "owner", "retry_at",
                 "created_at", "updated_at", "finished_at",
                 # v8 (T19, integration candidates): the candidate of an integration op, and a task op's place in the
                 # integration queue (see INTEGRATION_DDL)
                 "candidate_sha", "candidate_branch", "parent_op", "integration_seq", "single_only", "held"]
MERGE_OPS_DDL = """
CREATE TABLE IF NOT EXISTS merge_ops (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL, kind TEXT NOT NULL,
  state TEXT NOT NULL, land_mode TEXT, attempt INTEGER DEFAULT 0, main_moves INTEGER DEFAULT 0,
  base_sha TEXT, branch_sha_before TEXT, branch_sha TEXT, onto_sha TEXT, rebased_sha TEXT,
  expected_old TEXT, validated_sha TEXT, gate_digest TEXT, rollback_tag TEXT,
  landed_sha TEXT, checkout_synced INTEGER DEFAULT 0, finish_sha TEXT,
  remote_sha_before TEXT, pr_number INTEGER DEFAULT 0, pr_merge_sha TEXT,
  error_class TEXT DEFAULT '', error TEXT DEFAULT '', cancel_requested INTEGER DEFAULT 0,
  owner TEXT, retry_at REAL DEFAULT 0, created_at REAL, updated_at REAL, finished_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS merge_ops_one_open ON merge_ops(task_id) WHERE finished_at IS NULL;
CREATE INDEX IF NOT EXISTS merge_ops_task ON merge_ops(task_id, created_at)
"""
# ``merge_ops.cancel_requested``: 0 none, 1 the user cancelled (the task ends cancelled), 2 the user took the task
# over (it goes back to ready, taken over). Honoured at step boundaries up to the compare-and-swap (decision T2/5).
CANCEL_NONE, CANCEL_USER, CANCEL_TAKEOVER = 0, 1, 2


def _db_migration_4(con: sqlite3.Connection) -> None:
    """3 -> 4: merge operations (T6)."""
    for stmt in MERGE_OPS_DDL.split(";"):
        if stmt.strip():
            con.execute(stmt)


# Acceptance-check evidence (T15; decision T13). One immutable row per run of a check by the merge gate on a candidate
# SHA: rows are only ever inserted (triggers refuse UPDATE and DELETE). A passed run is recorded at most once per
# (task, check, version, SHA); a failed or timed-out run at most once per op (a resumed gate reuses it).
EVIDENCE_COLS = ["id", "task_id", "check_id", "check_version", "kind", "command", "required", "sha", "op_id",
                 "session_id", "status", "exit_code", "started_at", "finished_at", "output", "output_truncated",
                 "log_path", "log_bytes", "created_at", "stage"]
EVIDENCE_DDL = """
CREATE TABLE IF NOT EXISTS evidence (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL, check_id TEXT NOT NULL, check_version TEXT NOT NULL, kind TEXT NOT NULL,
  command TEXT DEFAULT '', required INTEGER DEFAULT 1, sha TEXT NOT NULL, op_id TEXT DEFAULT '',
  session_id TEXT DEFAULT '', status TEXT NOT NULL, exit_code INTEGER,
  started_at REAL, finished_at REAL, output TEXT DEFAULT '', output_truncated INTEGER DEFAULT 0,
  log_path TEXT DEFAULT '', log_bytes INTEGER DEFAULT 0, created_at REAL
);
CREATE INDEX IF NOT EXISTS evidence_task ON evidence(task_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS evidence_one_pass ON evidence(task_id, check_id, check_version, sha)
  WHERE status = 'passed';
CREATE UNIQUE INDEX IF NOT EXISTS evidence_one_per_op ON evidence(task_id, check_id, check_version, sha, op_id);
CREATE TRIGGER IF NOT EXISTS evidence_no_update BEFORE UPDATE ON evidence
  BEGIN SELECT RAISE(ABORT, 'evidence is immutable'); END;
CREATE TRIGGER IF NOT EXISTS evidence_no_delete BEFORE DELETE ON evidence
  BEGIN SELECT RAISE(ABORT, 'evidence is immutable'); END
"""


def _db_migration_5(con: sqlite3.Connection) -> None:
    """4 -> 5: immutable, commit-bound acceptance-check evidence (T15)."""
    for stmt in re.split(r";\n", EVIDENCE_DDL):
        if stmt.strip():
            con.execute(stmt)


# Permission grants (T31): the user's answers to permission requests, narrowed to a scope, a pattern (or one exact
# action for a one-time grant) and an optional expiry. Rows are never deleted: using a one-time grant sets
# ``used_at``, revoking sets ``revoked_at``, and each grant, use and revocation is also an event.
GRANT_COLS = ["id", "scope", "scope_ref", "kind", "tool", "pattern", "action", "cwd", "once", "expires_at",
              "created_at", "granted_by", "actor", "task_id", "session_id", "inbox_id", "note", "used_at", "uses",
              "revoked_at", "revoked_by"]
GRANTS_DDL = """
CREATE TABLE IF NOT EXISTS grants (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scope TEXT NOT NULL, scope_ref TEXT DEFAULT '', kind TEXT DEFAULT '', tool TEXT DEFAULT '',
  pattern TEXT DEFAULT '', action TEXT DEFAULT '', cwd TEXT DEFAULT '', once INTEGER DEFAULT 0,
  expires_at REAL, created_at REAL, granted_by TEXT DEFAULT '', actor TEXT DEFAULT 'user',
  task_id TEXT DEFAULT '', session_id TEXT DEFAULT '', inbox_id INTEGER DEFAULT 0, note TEXT DEFAULT '',
  used_at REAL, uses INTEGER DEFAULT 0, revoked_at REAL, revoked_by TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS grants_scope ON grants(scope, scope_ref);
CREATE TRIGGER IF NOT EXISTS grants_no_delete BEFORE DELETE ON grants
  BEGIN SELECT RAISE(ABORT, 'grants are kept for the audit trail; revoke them instead'); END
"""
_PAT_TOOL = re.compile(r"^([\w*]+)")


def _db_migration_6(con: sqlite3.Connection) -> None:
    """5 -> 6: permission grants (T31). "Always allow" answers (``perm_extra:<kind>`` settings) become
    project grants for that kind, and a task's extra permissions (``grants:<task>``) become grants for that
    task, each recorded with a ``grant`` event. Re-running finds no settings left to move."""
    for stmt in re.split(r";\n", GRANTS_DDL):
        if stmt.strip():
            con.execute(stmt)
    now = time.time()
    rows = con.execute("SELECT key, value FROM settings WHERE key LIKE 'perm\\_extra:%' ESCAPE '\\' "
                       "OR key LIKE 'grants:%'").fetchall()
    for key, value in rows:
        try:
            patterns = [str(x) for x in json.loads(value or "[]") if str(x).strip()]
        except ValueError:
            patterns = []
        prefix, _, ref = key.partition(":")
        scope, kind, task_id = ("project", ref, "") if prefix == "perm_extra" else ("task", "", ref)
        for pat in patterns:
            m = _PAT_TOOL.match(pat.strip())
            cur = con.execute(
                "INSERT INTO grants(scope,scope_ref,kind,tool,pattern,created_at,granted_by,actor,task_id,note) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (scope, task_id, kind, m.group(1) if m else "", pat.strip(), now, "", "user", task_id,
                 f"migrated from the {key} setting"))
            data = {"grant_id": int(cur.lastrowid), "scope": scope, "scope_ref": task_id, "kind": kind,
                    "pattern": pat.strip(), "once": False, "expires_at": None, "migrated": True}
            con.execute("INSERT INTO events(task_id,type,data,ts,v,actor,reason) VALUES(?,?,?,?,?,?,?)",
                        (task_id or None, "grant", json.dumps(data), now, EVENT_V, "system",
                         f"migrated an earlier permission answer ({key})"))
        con.execute("DELETE FROM settings WHERE key=?", (key,))


def _db_migration_7(con: sqlite3.Connection) -> None:
    """6 -> 7: tasks keep their interface contracts (T26), ``produces`` and ``consumes`` as JSON lists."""
    _add_missing_columns(con, "tasks", [("produces", "TEXT DEFAULT '[]'"), ("consumes", "TEXT DEFAULT '[]'")])


# Integration candidates (T19; design .workgang/reviews/T18.md, section 9). An integration op is a ``merge_ops`` row of
# kind ``integration``; ``op_tasks`` links it to the task ops it carries, in the recorded order (``position``), with
# each task's SHAs before and after it was applied to the candidate and the patch ids that tie the task gate's
# evidence to the landed commits. A task op waiting in AWAITING_INTEGRATION keeps its queue place
# (``integration_seq``), whether it may only go alone (``single_only``, after a batch was split) and whether a person
# holds it (``held``). Evidence rows say which gate produced them: ``stage`` is ``task`` or ``integration``.
OP_TASK_COLS = ["op_id", "task_id", "position", "status", "task_op_id", "onto_sha", "validated_sha", "pre_sha",
                "tip_sha", "patch_id", "task_patch_id", "updated_at"]
INTEGRATION_DDL = """
CREATE TABLE IF NOT EXISTS op_tasks (
  op_id TEXT NOT NULL, task_id TEXT NOT NULL, position INTEGER NOT NULL, status TEXT DEFAULT 'included',
  task_op_id TEXT DEFAULT '', onto_sha TEXT DEFAULT '', validated_sha TEXT DEFAULT '', pre_sha TEXT DEFAULT '',
  tip_sha TEXT DEFAULT '', patch_id TEXT DEFAULT '', task_patch_id TEXT DEFAULT '', updated_at REAL,
  PRIMARY KEY (op_id, task_id)
);
CREATE INDEX IF NOT EXISTS op_tasks_task ON op_tasks(task_id)
"""


def _db_migration_8(con: sqlite3.Connection) -> None:
    """7 -> 8: integration candidates (T19)."""
    _add_missing_columns(con, "merge_ops", [("candidate_sha", "TEXT DEFAULT ''"), ("candidate_branch", "TEXT DEFAULT ''"),
                                            ("parent_op", "TEXT DEFAULT ''"), ("integration_seq", "INTEGER DEFAULT 0"),
                                            ("single_only", "INTEGER DEFAULT 0"), ("held", "INTEGER DEFAULT 0")])
    _add_missing_columns(con, "evidence", [("stage", "TEXT DEFAULT 'task'")])
    for stmt in INTEGRATION_DDL.split(";"):
        if stmt.strip():
            con.execute(stmt)


def _db_migration_9(con: sqlite3.Connection) -> None:
    """8 -> 9: tasks keep their sizing metadata and the actuals recorded when they finish (T24), as JSON objects."""
    _add_missing_columns(con, "tasks", [("sizing", "TEXT DEFAULT '{}'"), ("actuals", "TEXT DEFAULT '{}'")])


# T43: each run records where its cost came from (``pricing.COST_SOURCES``), its token counts, the backend and how it
# signed in, what the backend reported, Workgang's estimate and the price table that made it. ``cost_usd`` is the
# figure that counts and is NULL when the cost is unknown (``unavailable``), never 0.
RUN_USAGE_COLUMNS = [("backend", "TEXT DEFAULT ''"), ("auth_mode", "TEXT DEFAULT ''"),
                     ("input_tokens", "INTEGER DEFAULT 0"), ("output_tokens", "INTEGER DEFAULT 0"),
                     ("cache_read_tokens", "INTEGER DEFAULT 0"), ("cache_write_tokens", "INTEGER DEFAULT 0"),
                     ("cost_source", "TEXT DEFAULT 'unavailable'"), ("reported_usd", "REAL"), ("estimate_usd", "REAL"),
                     ("price_version", "TEXT DEFAULT ''"), ("priced_at", "REAL")]


def _db_migration_10(con: sqlite3.Connection) -> None:
    """9 -> 10: usage records with cost provenance (T43). Runs recorded before keep their cost: a positive one was
    reported by the backend; a zero one is unknown, so it becomes NULL (``unavailable``). Spend rows say their
    source too."""
    have = {r[1] for r in con.execute("PRAGMA table_info(runs)")}
    _add_missing_columns(con, "runs", RUN_USAGE_COLUMNS)
    if "cost_source" not in have:
        con.execute("UPDATE runs SET cost_source = 'reported', reported_usd = cost_usd WHERE cost_usd > 0")
        con.execute("UPDATE runs SET cost_source = 'unavailable', cost_usd = NULL "
                    "WHERE cost_usd IS NULL OR cost_usd <= 0")
    _add_missing_columns(con, "spend", [("cost_source", "TEXT DEFAULT 'reported'")])


# Entry n takes the database from version n to n + 1. Every step must be safe to re-run on a database that
# already has its changes: a ``user_version`` of 1 may or may not have had migration 1 applied (see above).
DB_MIGRATIONS: list[tuple[str, Callable[[sqlite3.Connection], None]]] = [
    ("fold in the columns added ad hoc by 0.1 and 0.2", _db_migration_1),
    ("structured, append-only events (actor, reason, previous and new state, correlation ids)", _db_migration_2),
    ("tasks keep structured acceptance checks", _db_migration_3),
    ("merge operations with their intent and observed SHAs", _db_migration_4),
    ("immutable acceptance-check evidence bound to the tested commit", _db_migration_5),
    ("narrow, expiring, auditable permission grants", _db_migration_6),
    ("tasks keep their interface contracts (produces, consumes)", _db_migration_7),
    ("integration candidates: the integration queue, op_tasks and evidence stages", _db_migration_8),
    ("tasks keep sizing metadata and recorded actuals (sizing, actuals)", _db_migration_9),
    ("usage records with cost provenance (tokens, cost source, estimate, price-table version)", _db_migration_10),
]
assert len(DB_MIGRATIONS) == DB_VERSION


def too_new_db_message(where: str, value: int) -> str:
    return (f"{where} is at database version {value}, but this Workgang understands version {DB_VERSION} at most. "
            "Upgrade Workgang (pip install -U workgang) to work on this project.")


def migrate_db(con: sqlite3.Connection) -> int:
    """Bring ``con``'s layout up to :data:`DB_VERSION` and record it in ``user_version``.

    The caller holds the transaction (``BEGIN IMMEDIATE``), so the steps and the new version commit together.
    Returns the version the database was at. Raises :class:`SchemaError` if it is newer than this Workgang.
    """
    start = int(con.execute("PRAGMA user_version").fetchone()[0])
    if start > DB_VERSION:
        raise SchemaError(too_new_db_message("state.db", start))
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            con.execute(stmt)
    # 0 and 1 are the same unversioned layout; migration 1 is idempotent, so run it for both
    for _, step in DB_MIGRATIONS[0 if start <= 1 else start:]:
        step(con)
    con.execute(f"PRAGMA user_version = {DB_VERSION}")
    return start


def backup_dir_for(db_path: Path) -> Path:
    """Where a pre-migration copy of ``db_path`` goes: the repository's git directory (never committed), or
    beside the database when it is not inside a git repository."""
    from .gitops import Git, GitError
    db_path = Path(db_path).resolve()
    repo = db_path.parent.parent if db_path.parent.name == ".workgang" else db_path.parent
    try:
        common = Git(repo).out("rev-parse", "--git-common-dir")
    except (GitError, OSError):
        return db_path.parent
    base = Path(common) if Path(common).is_absolute() else (repo / common)
    return base.resolve() / "workgang-backups"


def backup_db(con: sqlite3.Connection, db_path: Path, version: int) -> Path:
    """Copy the open database with SQLite's online backup (consistent under WAL, works on Windows)."""
    root = backup_dir_for(db_path)
    root.mkdir(parents=True, exist_ok=True)
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest = root / f"state-v{version}-{stamp}.db"
    out = sqlite3.connect(str(dest))
    try:
        con.backup(out)
    finally:
        out.close()
    return dest


# A busy or locked database (another Workgang process, `workgang status` beside `workgang run`, a backup tool) is
# waited for: SQLite's own busy timeout first, then a few bounded retries of the statement (T10). A database still
# busy after that raises ``sqlite3.OperationalError``; the scheduler loop survives it and tries again on its next pass.
# Tests shorten both.
BUSY_TIMEOUT_S = 2.0
# Some busy errors come back at once, without SQLite's busy handler waiting (a WAL snapshot or recovery race, seen on
# Windows with several writers), so the retries are more and shorter, and jittered: processes that collided and slept
# for the same time would only collide again.
BUSY_RETRY_DELAYS: tuple[float, ...] = (0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 2.0)
# Those immediate errors would use up the schedule in a few seconds, so a statement keeps retrying (with the last
# delay) until it has been busy for at least this long; seen on Windows CI with three processes writing at once.
BUSY_RETRY_MIN_S = 20.0
busy_retries = 0          # statements that needed a retry since start-up (diagnostics, tests)


def is_busy(error: BaseException) -> bool:
    """True for SQLITE_BUSY / SQLITE_LOCKED ("database is locked", "database table is locked"), never for a full disk
    or a read-only database, which no retry fixes."""
    text = str(error).lower()
    return isinstance(error, sqlite3.OperationalError) and ("locked" in text or "database is busy" in text)


def _retrying(fn: Callable[[], Any]) -> Any:
    global busy_retries
    started: float | None = None
    attempt = 0
    while True:
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if not is_busy(e):
                raise
            now = time.monotonic()
            started = now if started is None else started
            if attempt >= len(BUSY_RETRY_DELAYS) and now - started >= BUSY_RETRY_MIN_S:
                raise
            delay = BUSY_RETRY_DELAYS[min(attempt, len(BUSY_RETRY_DELAYS) - 1)] if BUSY_RETRY_DELAYS else 0.05
            attempt += 1
            busy_retries += 1
            time.sleep(delay * random.uniform(0.5, 1.5))


class _Connection(sqlite3.Connection):
    """A connection whose statements retry a few times while the database is busy (``BUSY_RETRY_DELAYS``). A
    statement that fails busy has had no effect, so running it again is safe, inside a transaction too."""

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:   # type: ignore[override]
        return _retrying(lambda: sqlite3.Connection.execute(self, sql, parameters))

    def executemany(self, sql: str, parameters: Any, /) -> sqlite3.Cursor:   # type: ignore[override]
        rows = list(parameters)
        return _retrying(lambda: sqlite3.Connection.executemany(self, sql, rows))


def connect(path: str, busy_timeout_s: float | None = None) -> sqlite3.Connection:
    """The store's connection: autocommit (transactions are explicit), a busy timeout and busy retries."""
    timeout = BUSY_TIMEOUT_S if busy_timeout_s is None else busy_timeout_s
    con = sqlite3.connect(path, timeout=timeout, check_same_thread=False, isolation_level=None, factory=_Connection)
    con.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    return con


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
        deadline=r["deadline"] or "", acceptance=json.loads(r["acceptance"] or "[]"),
        produces=json.loads(r["produces"] or "[]"), consumes=json.loads(r["consumes"] or "[]"),
        sizing=json.loads(r["sizing"] or "{}"), actuals=json.loads(r["actuals"] or "{}"),
    )


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._lock = threading.RLock()
        self.db = connect(self.path)
        self.db.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self._tx_depth = 0
        self.backup_path: Path | None = None   # set when opening migrated an existing database
        self.migrated_from: int | None = None
        self._open_migrate()
        self.listeners: list[Callable[[str, dict[str, Any]], None]] = []
        # T12 sets this to redact.redact_secrets: applied to event data and reasons on write, best effort
        self.redactor: Callable[[Any], Any] | None = None

    def _open_migrate(self) -> None:
        version = int(self.db.execute("PRAGMA user_version").fetchone()[0])
        if version > DB_VERSION:
            self.db.close()
            raise SchemaError(too_new_db_message(self.path, version))
        if version == DB_VERSION:
            return
        existing = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()
        if existing and self.path != ":memory:":
            self.backup_path = backup_db(self.db, Path(self.path), version)
        with self.transaction():
            # another process may have migrated while this one waited for the write lock
            if int(self.db.execute("PRAGMA user_version").fetchone()[0]) < DB_VERSION:
                start = migrate_db(self.db)
                self.migrated_from = start if existing else None

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """``BEGIN IMMEDIATE ... COMMIT`` (``ROLLBACK`` on any exception), holding the store lock. Nested calls
        join the outer transaction."""
        with self._lock:
            if self._tx_depth:
                self._tx_depth += 1
                try:
                    yield
                finally:
                    self._tx_depth -= 1
                return
            self.db.execute("BEGIN IMMEDIATE")
            self._tx_depth = 1
            try:
                yield
            except BaseException:
                self._tx_depth = 0
                self.db.execute("ROLLBACK")
                raise
            self._tx_depth = 0
            self.db.execute("COMMIT")

    # ---- events -------------------------------------------------------------------------------
    # Events are append-only: nothing updates or deletes them (triggers in the database enforce it).
    def _redact(self, value: Any) -> tuple[Any, bool]:
        if self.redactor is None:
            return value, False
        try:
            return self.redactor(value), False
        except Exception:   # best effort: a redactor bug never blocks the write; the row says it was skipped
            return value, True

    def _insert_event(self, type_: str, data: dict[str, Any], task_id: str | None, ts: float, *,
                      actor: str, reason: str, prev_state: str, new_state: str, commit_sha: str, op_id: str,
                      session_id: str, run_id: int) -> tuple[int, dict[str, Any], str]:
        if actor not in ACTORS:
            raise ValueError(f"unknown event actor {actor!r} (one of {', '.join(ACTORS)})")
        reason = " ".join(str(reason).split())[:REASON_MAX]
        data, skipped = self._redact(data)
        reason, skipped_r = self._redact(reason)
        if skipped or skipped_r:
            data = {**data, "redaction_skipped": True}
        cur = self.db.execute(
            "INSERT INTO events(task_id,type,data,ts,v,goal_id,plan_id,session_id,run_id,prev_state,new_state,actor,"
            "reason,commit_sha,op_id) VALUES(?,?,?,?,?,"
            "COALESCE((SELECT p.goal_id FROM tasks t JOIN plans p ON p.id = t.plan_id WHERE t.id = ?), ''),"
            "COALESCE((SELECT plan_id FROM tasks WHERE id = ?), ''),"
            "COALESCE(NULLIF(?, ''), (SELECT session_id FROM tasks WHERE id = ?), ''),?,?,?,?,?,?,?)",
            (task_id, type_, json.dumps(data, default=str), ts, EVENT_V, task_id, task_id, session_id, task_id,
             int(run_id or 0), prev_state, new_state, actor, reason, commit_sha, op_id))
        return int(cur.lastrowid), data, reason

    def _notify(self, type_: str, payload: dict[str, Any]) -> None:
        for fn in list(self.listeners):
            try:
                fn(type_, payload)
            except Exception:  # listeners must never break the engine
                pass

    def emit(self, type_: str, data: dict[str, Any], task_id: str | None = None, persist: bool = True, *,
             actor: str = "system", reason: str = "", prev_state: str = "", new_state: str = "",
             commit_sha: str = "", op_id: str = "", session_id: str = "", run_id: int = 0) -> int | None:
        """Record an event (unless ``persist`` is False: UI pushes) and tell the listeners. Returns its id."""
        ts = time.time()
        payload: dict[str, Any] = {"type": type_, "task_id": task_id, "data": data, "ts": ts}
        event_id = None
        if persist:
            with self._lock:
                event_id, stored, reason = self._insert_event(
                    type_, data, task_id, ts, actor=actor, reason=reason, prev_state=prev_state,
                    new_state=new_state, commit_sha=commit_sha, op_id=op_id, session_id=session_id, run_id=run_id)
            payload.update(id=event_id, actor=actor, reason=reason)
        self._notify(type_, payload)
        return event_id

    @staticmethod
    def _event_dict(r: sqlite3.Row) -> dict[str, Any]:
        return {"id": r["id"], "task_id": r["task_id"], "type": r["type"], "data": json.loads(r["data"]),
                "ts": r["ts"], "v": r["v"], "goal_id": r["goal_id"], "plan_id": r["plan_id"],
                "session_id": r["session_id"], "run_id": r["run_id"], "prev_state": r["prev_state"],
                "new_state": r["new_state"], "actor": r["actor"], "reason": r["reason"],
                "commit_sha": r["commit_sha"], "op_id": r["op_id"]}

    def events(self, task_id: str, after: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM (SELECT * FROM events WHERE task_id=? AND id>? ORDER BY id DESC LIMIT ?) ORDER BY id",
                (task_id, after, limit)).fetchall()
        return [self._event_dict(r) for r in rows]

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM events WHERE type IN ('status','merged','inbox','error') ORDER BY id DESC LIMIT ?",
                (limit,)).fetchall()
        return [self._event_dict(r) for r in rows]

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
        vals["acceptance"] = json.dumps(t.acceptance)
        vals["produces"] = json.dumps(t.produces)
        vals["consumes"] = json.dumps(t.consumes)
        t.sizing = normalise_sizing(t.sizing)
        vals["sizing"] = json.dumps(t.sizing)
        vals["actuals"] = json.dumps(normalise_actuals(t.actuals))
        vals["taken_over"] = int(t.taken_over)
        with self.transaction():
            cur = self.db.execute("SELECT status FROM tasks WHERE id=?", (t.id,)).fetchone()
            if cur is not None and cur["status"] != str(t.status):
                # a status change must go through update_task, which records it as an event
                raise ValueError(f"{t.id} exists as {cur['status']}; change its status with update_task")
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

    def update_task(self, task_id: str, *, actor: str = "system", reason: str = "", code: str = "",
                    commit_sha: str = "", op_id: str = "", **fields: Any) -> Task:
        """Change a task's fields. A status change is checked against ``models.TRANSITIONS`` and recorded as a
        ``status`` event (previous and new status, ``actor``, ``reason``, optional ``payload.code`` and
        ``commit_sha``) in the same SQLite transaction as the change itself."""
        if "status" in fields:
            fields["status"] = Status(fields["status"])
        if actor not in ACTORS:
            raise ValueError(f"unknown event actor {actor!r} (one of {', '.join(ACTORS)})")
        if "depends_on" in fields:
            fields["depends_on"] = json.dumps(fields["depends_on"])
        if "scope" in fields:
            fields["scope"] = json.dumps(list(fields["scope"] or []))
        if "acceptance" in fields:
            fields["acceptance"] = json.dumps(list(fields["acceptance"] or []))
        for k in ("produces", "consumes"):
            if k in fields:
                fields[k] = json.dumps(list(fields[k] or []))
        if "sizing" in fields:
            fields["sizing"] = json.dumps(normalise_sizing(fields["sizing"]))
        if "actuals" in fields:
            fields["actuals"] = json.dumps(normalise_actuals(fields["actuals"]))
        if "kind" in fields:
            fields["kind"] = str(Kind(fields["kind"]))
        if "taken_over" in fields:
            fields["taken_over"] = int(bool(fields["taken_over"]))
        fields["updated_at"] = time.time()
        cols = ",".join(f"{k}=?" for k in fields)
        status_payload: dict[str, Any] | None = None
        with self.transaction():   # read, check, write and record under one write lock
            t = self.task(task_id)
            if t is None:
                raise KeyError(task_id)
            if "status" in fields:
                check_transition(t.status, fields["status"])
                if fields["status"] == Status.DONE and t.status != Status.DONE and "actuals" not in fields:
                    fields["actuals"] = json.dumps(self._actuals(task_id, float(fields.get("cost_usd", t.cost_usd))))
                    cols = ",".join(f"{k}=?" for k in fields)
                fields["status"] = str(fields["status"])
            self.db.execute(f"UPDATE tasks SET {cols} WHERE id=?", [*fields.values(), task_id])
            new_t = self.task(task_id)
            assert new_t is not None
            if "status" in fields and t.status != new_t.status:
                data: dict[str, Any] = {"from": str(t.status), "to": str(new_t.status), "title": new_t.title}
                if code:
                    data["code"] = code
                ts = time.time()
                event_id, data, reason = self._insert_event(
                    "status", data, task_id, ts, actor=actor, reason=reason or "no reason given",
                    prev_state=str(t.status), new_state=str(new_t.status), commit_sha=commit_sha, op_id=op_id,
                    session_id="", run_id=0)
                status_payload = {"type": "status", "task_id": task_id, "data": data, "ts": ts, "id": event_id,
                                  "actor": actor, "reason": reason, "op_id": op_id}
        if status_payload is not None:   # listeners hear about committed changes only
            self._notify("status", status_payload)
        self.emit("task", {"task": new_t.to_dict()}, task_id=task_id, persist=False)
        return new_t

    def _actuals(self, task_id: str, cost_usd: float) -> dict[str, Any]:
        """What a task took, recorded next to its estimate when it moves to ``done`` (T24): the run time of its
        sessions, its cost, and the number of distinct files its merges changed (from the ``merged`` events; left
        out when none lists files, as with a pull request merged on GitHub)."""
        out: dict[str, Any] = {"cost_usd": cost_usd}
        runs = self.db.execute("SELECT started_at, ended_at FROM runs WHERE task_id=? AND ended_at IS NOT NULL",
                               (task_id,)).fetchall()
        if runs:
            out["duration_s"] = sum(max(0.0, (r["ended_at"] or 0) - (r["started_at"] or 0)) for r in runs)
        files: set[str] = set()
        listed = False
        for r in self.db.execute("SELECT data FROM events WHERE task_id=? AND type='merged'", (task_id,)):
            try:
                data = json.loads(r["data"] or "{}")
            except ValueError:
                continue
            if isinstance(data.get("files"), list):
                listed = True
                files.update(str(f) for f in data["files"])
        if listed:
            out["files_changed"] = len(files)
        return normalise_actuals(out)

    def set_status(self, task_id: str, status: Status, *, actor: str = "system", reason: str = "",
                   **extra: Any) -> Task:
        return self.update_task(task_id, status=status, actor=actor, reason=reason, **extra)

    # ---- merge operations ---------------------------------------------------------------------
    # The rows are written by ``merge.MergeOps``, which checks the operation state machine; the store only
    # persists a change and its ``merge_step`` event in one transaction.
    @staticmethod
    def _op_dict(r: sqlite3.Row | None) -> dict[str, Any] | None:
        return {c: r[c] for c in MERGE_OP_COLS} if r is not None else None

    def merge_op(self, op_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._op_dict(self.db.execute("SELECT * FROM merge_ops WHERE id=?", (op_id,)).fetchone())

    def open_merge_op(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._op_dict(self.db.execute(
                "SELECT * FROM merge_ops WHERE task_id=? AND finished_at IS NULL", (task_id,)).fetchone())

    def merge_ops(self, task_id: str | None = None, open_only: bool = False) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM merge_ops WHERE 1=1", []
        if task_id:
            q += " AND task_id=?"
            args.append(task_id)
        if open_only:
            q += " AND finished_at IS NULL"
        with self._lock:
            rows = self.db.execute(q + " ORDER BY created_at, rowid", args).fetchall()
        return [d for d in (self._op_dict(r) for r in rows) if d is not None]

    def merge_op_events(self, op_id: str) -> list[dict[str, Any]]:
        """Every event correlated with an operation (``merge_step``, ``merge_op``, status changes), in order."""
        with self._lock:
            rows = self.db.execute("SELECT * FROM events WHERE op_id=? ORDER BY id", (op_id,)).fetchall()
        return [self._event_dict(r) for r in rows]

    def insert_merge_op(self, task_id: str, kind: str, state: str, *, actor: str, reason: str,
                        data: dict[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
        unknown = set(fields) - set(MERGE_OP_COLS)
        if unknown:
            raise ValueError(f"unknown merge_ops columns: {sorted(unknown)}")
        now = time.time()
        with self.transaction():
            op_id = self.next_id("M")
            row = {"id": op_id, "task_id": task_id, "kind": kind, "state": state, "created_at": now,
                   "updated_at": now, **fields}
            self.db.execute(f"INSERT INTO merge_ops({','.join(row)}) VALUES({','.join('?' * len(row))})",
                            list(row.values()))
            self.emit("merge_step", {"step": state, "phase": "intent", **(data or {}), **fields}, task_id=task_id,
                      actor=actor, reason=reason, new_state=state, op_id=op_id)
            op = self.merge_op(op_id)
        assert op is not None
        return op

    def update_merge_op(self, op_id: str, *, actor: str, reason: str, phase: str, state: str | None = None,
                        finished: bool = False, commit_sha: str = "", data: dict[str, Any] | None = None,
                        **fields: Any) -> dict[str, Any]:
        """Write ``fields`` (and ``state``) to the operation and record a ``merge_step`` event (``phase`` intent or
        observed) correlated with it, in one transaction. ``finished`` closes the operation."""
        unknown = set(fields) - set(MERGE_OP_COLS)
        if unknown:
            raise ValueError(f"unknown merge_ops columns: {sorted(unknown)}")
        with self.transaction():
            old = self.merge_op(op_id)
            if old is None:
                raise KeyError(op_id)
            row = dict(fields, updated_at=time.time())
            if state is not None:
                row["state"] = state
            if finished:
                row["finished_at"] = row["updated_at"]
            self.db.execute(f"UPDATE merge_ops SET {','.join(f'{k}=?' for k in row)} WHERE id=?",
                            [*row.values(), op_id])
            new_state = state or old["state"]
            self.emit("merge_step", {"step": new_state, "phase": phase, **(data or {}), **fields},
                      task_id=old["task_id"], actor=actor, reason=reason,
                      prev_state=old["state"] if state is not None else "", new_state=new_state if state else "",
                      commit_sha=commit_sha, op_id=op_id)
            op = self.merge_op(op_id)
        assert op is not None
        return op

    def request_merge_op_cancel(self, op_id: str, value: int, states: tuple[str, ...]) -> bool:
        """Set ``cancel_requested`` if the operation is still open and in one of ``states`` (atomic with the
        worker's guarded steps). Returns whether it was set."""
        marks = ",".join("?" * len(states))
        with self.transaction():
            cur = self.db.execute(f"UPDATE merge_ops SET cancel_requested=?, updated_at=? WHERE id=? AND "
                                  f"finished_at IS NULL AND state IN ({marks})", [value, time.time(), op_id, *states])
        return cur.rowcount == 1

    # ---- integration candidates (T19) ---------------------------------------------------------
    def add_op_task(self, op_id: str, task_id: str, position: int, **fields: Any) -> None:
        unknown = set(fields) - set(OP_TASK_COLS)
        if unknown:
            raise ValueError(f"unknown op_tasks columns: {sorted(unknown)}")
        row = {"op_id": op_id, "task_id": task_id, "position": position, "updated_at": time.time(), **fields}
        with self.transaction():
            self.db.execute(f"INSERT OR REPLACE INTO op_tasks({','.join(row)}) VALUES({','.join('?' * len(row))})",
                            list(row.values()))

    def update_op_task(self, op_id: str, task_id: str, **fields: Any) -> None:
        unknown = set(fields) - set(OP_TASK_COLS)
        if unknown:
            raise ValueError(f"unknown op_tasks columns: {sorted(unknown)}")
        row = dict(fields, updated_at=time.time())
        with self.transaction():
            self.db.execute(f"UPDATE op_tasks SET {','.join(f'{k}=?' for k in row)} WHERE op_id=? AND task_id=?",
                            [*row.values(), op_id, task_id])

    def op_tasks(self, op_id: str) -> list[dict[str, Any]]:
        """The tasks an integration op carries, in their recorded order."""
        with self._lock:
            rows = self.db.execute("SELECT * FROM op_tasks WHERE op_id=? ORDER BY position", (op_id,)).fetchall()
        return [{c: r[c] for c in OP_TASK_COLS} for r in rows]

    def task_op_links(self, task_id: str) -> list[dict[str, Any]]:
        """Every integration op a task was part of, oldest first."""
        with self._lock:
            rows = self.db.execute("SELECT * FROM op_tasks WHERE task_id=? ORDER BY rowid", (task_id,)).fetchall()
        return [{c: r[c] for c in OP_TASK_COLS} for r in rows]

    # ---- acceptance-check evidence (T15) ------------------------------------------------------
    # Insert-only: there is no update or delete method, and triggers in the database refuse both.
    @staticmethod
    def _evidence_dict(r: sqlite3.Row) -> dict[str, Any]:
        d = {c: r[c] for c in EVIDENCE_COLS}
        d["required"] = bool(d["required"])
        d["output_truncated"] = bool(d["output_truncated"])
        return d

    def insert_evidence(self, row: dict[str, Any], *, reason: str = "", actor: str = "git") -> dict[str, Any]:
        """Record one evidence row and its ``evidence`` event (correlated by op and commit) in one transaction.
        ``actor`` is ``git`` for the merge gate's runs and ``user`` for human verdicts and waivers (T16)."""
        unknown = set(row) - set(EVIDENCE_COLS)
        if unknown or "id" in row:
            raise ValueError(f"bad evidence columns: {sorted(unknown | ({'id'} & set(row)))}")
        row = {**row, "created_at": time.time()}
        from .evidence import redact_text   # T126: output, notes and commands keep no secrets
        for col in ("output", "command"):
            if isinstance(row.get(col), str) and row[col]:
                row[col] = redact_text(self, row[col])
        with self.transaction():
            cur = self.db.execute(f"INSERT INTO evidence({','.join(row)}) VALUES({','.join('?' * len(row))})",
                                  list(row.values()))
            eid = int(cur.lastrowid)
            self.emit("evidence", {"evidence_id": eid, "check_id": row["check_id"], "kind": row["kind"],
                                   "status": row["status"], "exit_code": row.get("exit_code"),
                                   "required": bool(row.get("required", True)),
                                   "check_version": row["check_version"]},
                      task_id=row["task_id"], actor=actor, reason=reason, commit_sha=row["sha"],
                      op_id=row.get("op_id", ""), session_id=row.get("session_id") or "")
            out = self.db.execute("SELECT * FROM evidence WHERE id=?", (eid,)).fetchone()
        return self._evidence_dict(out)

    def evidence(self, task_id: str, *, check_id: str = "", check_version: str = "",
                 sha: str = "") -> list[dict[str, Any]]:
        """A task's evidence rows, oldest first, optionally narrowed to one check, version and tested SHA."""
        q, args = "SELECT * FROM evidence WHERE task_id=?", [task_id]
        for col, val in (("check_id", check_id), ("check_version", check_version), ("sha", sha)):
            if val:
                q += f" AND {col}=?"
                args.append(val)
        with self._lock:
            rows = self.db.execute(q + " ORDER BY id", args).fetchall()
        return [self._evidence_dict(r) for r in rows]

    # ---- inbox --------------------------------------------------------------------------------
    # ---- permission grants (T31) --------------------------------------------------------------
    @staticmethod
    def _row_to_grant(r: sqlite3.Row) -> Grant:
        d = {k: r[k] for k in GRANT_COLS}
        d["once"] = bool(d["once"])
        for k in ("scope_ref", "kind", "tool", "pattern", "action", "cwd", "granted_by", "task_id", "session_id",
                  "note", "revoked_by"):
            d[k] = d[k] or ""
        d["inbox_id"], d["uses"], d["created_at"] = d["inbox_id"] or 0, d["uses"] or 0, d["created_at"] or 0.0
        return Grant(**d)

    def _grant_event(self, type_: str, g: Grant, *, actor: str, reason: str, task_id: str = "",
                     session_id: str = "", extra: dict[str, Any] | None = None) -> None:
        data = {"grant_id": g.id, "scope": g.scope, "scope_ref": g.scope_ref, "kind": g.kind, "tool": g.tool,
                "pattern": g.pattern, "once": g.once, "expires_at": g.expires_at, "granted_by": g.granted_by,
                "requested_by": g.task_id, "inbox_id": g.inbox_id, **(extra or {})}
        if g.once:
            data.update(action=g.action, cwd=g.cwd)
        self.emit(type_, data, task_id=(task_id or g.task_id or None), actor=actor, reason=reason,
                  session_id=session_id)

    def insert_grant(self, g: Grant, *, reason: str = "") -> Grant:
        """Record a grant and its ``grant`` event in one transaction. Only a person grants (``actor`` user)."""
        if g.actor != "user":
            raise ValueError("only a person can grant a permission, not an agent")
        if g.scope not in ("task", "plan", "project"):
            raise ValueError(f"unknown grant scope {g.scope!r} (task, plan or project)")
        if g.scope != "project" and not g.scope_ref:
            raise ValueError(f"a {g.scope} grant needs the {g.scope} it applies to")
        row = {k: getattr(g, k) for k in GRANT_COLS if k not in ("id", "used_at", "uses", "revoked_at", "revoked_by")}
        row["once"] = int(g.once)
        row["created_at"] = g.created_at or time.time()
        with self.transaction():
            cur = self.db.execute(f"INSERT INTO grants({','.join(row)}) VALUES({','.join('?' * len(row))})",
                                  list(row.values()))
            out = self.grant(int(cur.lastrowid))
            assert out is not None
            self._grant_event("grant", out, actor="user", reason=reason or f"{out.granted_by or 'the user'} granted "
                              f"{'one use of ' if out.once else ''}{out.pattern or out.action}",
                              session_id=out.session_id)
        return out

    def grant(self, grant_id: int) -> Grant | None:
        with self._lock:
            r = self.db.execute("SELECT * FROM grants WHERE id=?", (int(grant_id),)).fetchone()
        return self._row_to_grant(r) if r else None

    def grants(self, *, active_only: bool = False, scope: str | None = None, scope_ref: str | None = None,
               now: float | None = None) -> list[Grant]:
        q, args = "SELECT * FROM grants WHERE 1=1", []
        if scope is not None:
            q, args = q + " AND scope=?", [*args, scope]
        if scope_ref is not None:
            q, args = q + " AND scope_ref=?", [*args, scope_ref]
        with self._lock:
            rows = self.db.execute(q + " ORDER BY id", args).fetchall()
        out = [self._row_to_grant(r) for r in rows]
        return [g for g in out if g.active(now)] if active_only else out

    def grants_for(self, task: Task, now: float | None = None) -> list[Grant]:
        """The live grants that apply to ``task``: its own, its plan's and the project's (for its kind)."""
        return [g for g in self.grants(active_only=True, now=now) if g.applies_to(task.id, task.plan_id, str(task.kind))]

    def use_grant(self, grant_id: int, *, task_id: str, session_id: str = "", action: str = "") -> bool:
        """Record a use of a grant. A one-time grant is spent by it: the update only succeeds while the grant
        is unused, unrevoked and unexpired, so two uses can't both pass. Returns whether the use is allowed."""
        now = time.time()
        with self.transaction():
            g = self.grant(grant_id)
            if g is None or not g.active(now):
                return False
            cur = self.db.execute(
                "UPDATE grants SET used_at=?, uses=uses+1 WHERE id=? AND revoked_at IS NULL "
                "AND (expires_at IS NULL OR expires_at > ?)" + (" AND used_at IS NULL" if g.once else ""),
                (now, grant_id, now))
            if cur.rowcount != 1:
                return False
            self._grant_event("grant_used", g, actor="agent", task_id=task_id, session_id=session_id,
                              reason=f"{'spent one-time' if g.once else 'used'} grant #{g.id}",
                              extra={"used_for": action[:500]})
        return True

    def revoke_grant(self, grant_id: int, *, by: str, actor: str = "user", reason: str = "") -> Grant:
        with self.transaction():
            g = self.grant(grant_id)
            if g is None:
                raise KeyError(f"no grant #{grant_id}")
            if g.revoked_at is not None:
                return g
            self.db.execute("UPDATE grants SET revoked_at=?, revoked_by=? WHERE id=?", (time.time(), by, grant_id))
            out = self.grant(grant_id)
            assert out is not None
            self._grant_event("grant_revoked", out, actor=actor, reason=reason or f"{by} revoked grant #{grant_id}",
                              extra={"revoked_by": by})
        return out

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
                "INSERT INTO runs(task_id,session_id,mode,kind,started_at,budget_usd,handoff,model,cost_usd,"
                "cost_source) VALUES(?,?,?,?,?,?,?,?,NULL,'unavailable')",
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

    def reprice_run(self, run_id: int, estimate_usd: float | None, price_version: str, priced_at: float) -> float:
        """Record a new estimate for a run (``ledger.recalculate``). An ``estimated`` run's cost follows it and its
        task's total moves by the difference, which is returned; any other run's cost is left alone (0.0)."""
        with self._lock:
            r = self.db.execute("SELECT task_id, cost_source, cost_usd FROM runs WHERE id=?", (run_id,)).fetchone()
            if r is None:
                return 0.0
            self.db.execute("UPDATE runs SET estimate_usd=?, price_version=?, priced_at=? WHERE id=?",
                            (estimate_usd, price_version, priced_at, run_id))
            if r["cost_source"] != "estimated" or estimate_usd is None:
                return 0.0
            delta = float(estimate_usd) - float(r["cost_usd"] or 0.0)
            self.db.execute("UPDATE runs SET cost_usd=? WHERE id=?", (estimate_usd, run_id))
            if delta:
                self.db.execute("UPDATE tasks SET cost_usd = cost_usd + ? WHERE id=?", (delta, r["task_id"]))
        return delta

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
    def add_spend(self, task_id: str, usd: float | None, source: str = "reported") -> None:
        if not usd:
            return
        day = time.strftime("%Y-%m-%d")
        with self._lock:
            self.db.execute("INSERT INTO spend(day,task_id,usd,cost_source) VALUES(?,?,?,?)",
                            (day, task_id, usd, source))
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
