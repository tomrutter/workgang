"""`workgang data`: inspect, export, purge and reset the runtime data Workgang keeps (T100; design T98).

Runtime data lives outside git: ``.workgang/state.db`` (with its ``-wal``/``-shm`` files), ``.workgang/evidence/``,
``.workgang/uploads/``, ``.workgang/STATUS.md`` and the backups in ``<git dir>/workgang-backups/``. Committed files
(config, goals, plans, tasks, reviews, context) are never touched here.

Purge deletes by category, for finished tasks (done, rejected, cancelled) only, and only rows older than a date:

- ``transcripts``: the agent transcript events (what sessions said, saw and ran);
- ``prompts``: prompt bodies in the remaining events (replaced by a size-and-hash stub), queued messages;
- ``events``: every remaining event of those tasks;
- ``evidence``: a task's evidence rows and log files, whole tasks only (decision T98/5);
- ``uploads``: files in ``.workgang/uploads/`` older than the date.

The event log and the evidence table are append-only by triggers. Purge drops those triggers inside its own
transaction and puts them back before committing, so nothing else can change a row. Afterwards it sets
``secure_delete``, checkpoints the WAL with TRUNCATE and runs VACUUM, so the deleted text is gone from the database
files and not just unlinked. A ``pre-purge`` backup is taken first unless ``no_backup``. To really forget something,
purge with ``no_backup`` and ``backups``, which also deletes the backups that still hold it.
"""
from __future__ import annotations

import datetime as _dt
import json
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from .redact import PROMPT_FIELDS, Redactor, prompt_stub, redact_export
from .store import Store, backup_dir_for
from .timeline import TRANSCRIPT_TYPES, export as export_events

CATEGORIES = ("transcripts", "prompts", "events", "evidence", "uploads")
FINISHED = ("done", "rejected", "cancelled")
RUNTIME = ("state.db", "state.db-wal", "state.db-shm", "STATUS.md")


class DataError(Exception):
    pass


def paths(repo: Path) -> dict[str, Path]:
    w = Path(repo).resolve() / ".workgang"
    return {"dir": w, "db": w / "state.db", "evidence": w / "evidence", "uploads": w / "uploads",
            "backups": backup_dir_for(w / "state.db")}


def _size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    if p.is_dir():
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    return 0


def _files(p: Path) -> int:
    return sum(1 for f in p.rglob("*") if f.is_file()) if p.is_dir() else 0


def parse_date(text: str) -> float:
    """An ISO date or date-time (local time when no zone is given) as a POSIX timestamp."""
    try:
        d = _dt.datetime.fromisoformat(text.strip())
    except ValueError as e:
        raise DataError(f"not an ISO date: {text!r} (for example 2026-12-01)") from e
    return d.timestamp()


# ==== inspect ===================================================================================================
def inspect(repo: Path) -> dict[str, Any]:
    """What is stored, where, and how much, by category."""
    p = paths(repo)
    out: dict[str, Any] = {"repo": str(Path(repo).resolve()), "files": {}, "categories": {}}
    for name in RUNTIME:
        f = p["dir"] / name
        if f.exists():
            out["files"][name] = f.stat().st_size
    cats = out["categories"]
    if p["db"].exists():
        s = Store(p["db"])
        try:
            db = s.db
            ttypes = sorted(TRANSCRIPT_TYPES)
            q = ",".join("?" * len(ttypes))
            n_tr, b_tr = db.execute(f"SELECT COUNT(*), COALESCE(SUM(LENGTH(data)),0) FROM events WHERE type IN ({q})",
                                    ttypes).fetchone()
            n_ev, b_ev = db.execute(f"SELECT COUNT(*), COALESCE(SUM(LENGTH(data)),0) FROM events "
                                    f"WHERE type NOT IN ({q})", ttypes).fetchone()
            ptypes = sorted(set(PROMPT_FIELDS) - TRANSCRIPT_TYPES)
            n_pr = db.execute(f"SELECT COUNT(*) FROM events WHERE type IN ({','.join('?' * len(ptypes))})",
                              ptypes).fetchone()[0]
            n_evd = db.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
            cats["transcripts"] = {"events": n_tr, "bytes": b_tr}
            cats["prompts"] = {"events": n_pr}
            cats["events"] = {"events": n_ev, "bytes": b_ev}
            cats["evidence"] = {"rows": n_evd, "log_files": _files(p["evidence"]), "bytes": _size(p["evidence"])}
            cats["tasks"] = {row[0]: row[1] for row in db.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status")}
            cats["inbox"] = {"open": db.execute("SELECT COUNT(*) FROM inbox WHERE open=1").fetchone()[0],
                             "total": db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]}
            cats["usage"] = {"runs": db.execute("SELECT COUNT(*) FROM runs").fetchone()[0]}
        finally:
            s.db.close()
    cats["uploads"] = {"files": _files(p["uploads"]), "bytes": _size(p["uploads"])}
    backups = sorted(x for x in p["backups"].iterdir()) if p["backups"].is_dir() else []
    cats["backups"] = {"folder": str(p["backups"]), "count": len(backups), "bytes": sum(_size(b) for b in backups)}
    return out


def render_inspect(info: dict[str, Any]) -> str:
    c = info["categories"]
    lines = [f"Runtime data for {info['repo']} (not in git):"]
    for name, size in info["files"].items():
        lines.append(f"  .workgang/{name:<14} {size:>12,} bytes")
    if "transcripts" in c:
        lines += [f"  transcripts      {c['transcripts']['events']:>8,} events, {c['transcripts']['bytes']:,} bytes",
                  f"  prompt events    {c['prompts']['events']:>8,}",
                  f"  other events     {c['events']['events']:>8,} events, {c['events']['bytes']:,} bytes",
                  f"  evidence         {c['evidence']['rows']:>8,} rows, {c['evidence']['log_files']} log files, "
                  f"{c['evidence']['bytes']:,} bytes",
                  f"  tasks            " + ", ".join(f"{k} {v}" for k, v in sorted(c["tasks"].items())),
                  f"  inbox            {c['inbox']['open']} open of {c['inbox']['total']}",
                  f"  usage            {c['usage']['runs']:,} runs"]
    lines.append(f"  uploads          {c['uploads']['files']:>8,} files, {c['uploads']['bytes']:,} bytes")
    lines.append(f"  backups          {c['backups']['count']:>8,} in {c['backups']['folder']}, "
                 f"{c['backups']['bytes']:,} bytes")
    return "\n".join(lines)


# ==== export ====================================================================================================
def export(repo: Path, out_dir: Path, *, transcripts: bool = False, prompts: bool = False,
           redactor: Redactor | None = None) -> dict[str, Any]:
    """Plans, events, evidence and usage as JSON files in ``out_dir``, with secrets redacted (T12) and, unless
    asked, transcripts left out and prompt bodies replaced by a size and hash."""
    p = paths(repo)
    if not p["db"].exists():
        raise DataError(f"no Workgang state in {repo}")
    out_dir.mkdir(parents=True, exist_ok=True)
    s = Store(p["db"])
    try:
        plans = {"goals": [g.__dict__ for g in s.goals()], "plans": [x.__dict__ for x in s.plans()],
                 "tasks": [t.to_dict() for t in s.tasks()]}
        doc = export_events(s, prompts=prompts, redactor=redactor)
        if not transcripts:
            doc["events"] = [e for e in doc["events"] if e.get("type") not in TRANSCRIPT_TYPES]
        doc["transcripts"] = "included" if transcripts else "left out"
        ev_rows = [dict(r) for r in s.db.execute("SELECT * FROM evidence ORDER BY id")]
        usage = {"runs": [dict(r) for r in s.db.execute("SELECT * FROM runs ORDER BY id")],
                 "spend": [dict(r) for r in s.db.execute("SELECT * FROM spend")]}
    finally:
        s.db.close()
    written = {}
    for name, obj in (("plans.json", plans), ("events.json", doc),
                      ("evidence.json", redact_export(ev_rows, prompts=True, redactor=redactor)),
                      ("usage.json", usage)):
        f = out_dir / name
        f.write_text(json.dumps(redact_export(obj, prompts=True, redactor=redactor), indent=2, default=str) + "\n",
                     encoding="utf-8", newline="\n")
        written[name] = f.stat().st_size
    return {"dir": str(out_dir), "files": written, "transcripts": doc["transcripts"],
            "prompts": "included" if prompts else "redacted"}


# ==== backups ===================================================================================================
def backup(repo: Path, reason: str) -> Path:
    """A consistent copy of state.db (SQLite backup API), evidence/ and uploads/ in the backups folder."""
    p = paths(repo)
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest = p["backups"] / f"{stamp}-{reason}"
    dest.mkdir(parents=True)
    if p["db"].exists():
        src = sqlite3.connect(str(p["db"]))
        out = sqlite3.connect(str(dest / "state.db"))
        try:
            src.backup(out)
        finally:
            out.close()
            src.close()
    for name in ("evidence", "uploads"):
        if p[name].is_dir():
            shutil.copytree(p[name], dest / name)
    (dest / "manifest.json").write_text(json.dumps({"reason": reason, "created_at": time.time()}, indent=2) + "\n",
                                        encoding="utf-8", newline="\n")
    return dest


def remove_backups(repo: Path) -> int:
    """Delete every backup Workgang made for this repository (pre-migration copies included)."""
    folder = paths(repo)["backups"]
    if not folder.is_dir():
        return 0
    n = 0
    for b in list(folder.iterdir()):
        if b.is_dir():
            shutil.rmtree(b)
        else:
            b.unlink()
        n += 1
    return n


# ==== purge =====================================================================================================
def _without_triggers(con: sqlite3.Connection, tables: tuple[str, ...]) -> list[str]:
    rows = con.execute(f"SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name IN "
                       f"({','.join('?' * len(tables))})", tables).fetchall()
    for name, _ in rows:
        con.execute(f'DROP TRIGGER "{name}"')
    return [sql for _, sql in rows]


def purge(repo: Path, before: float, categories: list[str] | tuple[str, ...] = CATEGORIES, *,
          task: str = "", backups: bool = False, no_backup: bool = False) -> dict[str, Any]:
    """Delete eligible runtime data older than ``before`` (see the module docstring). Returns counts."""
    bad = [c for c in categories if c not in CATEGORIES]
    if bad:
        raise DataError(f"unknown categor{'y' if len(bad) == 1 else 'ies'}: {', '.join(bad)} "
                        f"(choose from {', '.join(CATEGORIES)})")
    result = _purge(repo, {c: before for c in categories}, task=task, backups=backups, no_backup=no_backup)
    result = {"before": before, "categories": list(categories), **result}
    _record(paths(repo)["db"], result)
    return result


def _purge(repo: Path, cutoffs: dict[str, float], *, task: str = "", backups: bool = False,
           no_backup: bool = False, vacuum_always: bool = True) -> dict[str, Any]:
    """Each category in ``cutoffs`` deletes what is older than its own cutoff. Nothing is recorded here."""
    p = paths(repo)
    result: dict[str, Any] = {"deleted": {}}
    if not no_backup:
        result["backup"] = str(backup(repo, "pre-purge"))
    if p["db"].exists():
        con = sqlite3.connect(str(p["db"]), isolation_level=None, timeout=30)
        try:
            con.execute("PRAGMA secure_delete=ON")
            tasks = [r[0] for r in con.execute(
                f"SELECT id FROM tasks WHERE status IN ({','.join('?' * len(FINISHED))})"
                + (" AND id=?" if task else ""), (*FINISHED, *((task,) if task else ())))]
            if task and not tasks:
                raise DataError(f"{task} is not finished (done, rejected or cancelled), or doesn't exist")
            result["tasks"] = tasks
            con.execute("BEGIN IMMEDIATE")
            try:
                saved = _without_triggers(con, ("events", "evidence"))
                result["deleted"] = _purge_rows(con, p, tasks, cutoffs)
                for sql in saved:
                    con.execute(sql)
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
            if vacuum_always or any(result["deleted"].values()):
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                con.execute("VACUUM")
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError as e:
            raise DataError(f"could not purge state.db ({e}); stop `workgang serve` and `workgang run` first") from e
        finally:
            con.close()
    if "uploads" in cutoffs and p["uploads"].is_dir():
        n = 0
        for f in sorted(p["uploads"].rglob("*"), reverse=True):
            if f.is_file() and f.stat().st_mtime < cutoffs["uploads"]:
                f.unlink()
                n += 1
            elif f.is_dir() and not any(f.iterdir()):
                f.rmdir()
        result["deleted"]["upload_files"] = n
    if backups:
        result["deleted"]["backups"] = remove_backups(repo)
    else:
        folder = p["backups"]
        result["backups_kept"] = len(list(folder.iterdir())) if folder.is_dir() else 0
    return result


def _purge_rows(con: sqlite3.Connection, p: dict[str, Path], tasks: list[str],
                cutoffs: dict[str, float]) -> dict[str, int]:
    out: dict[str, int] = {}
    if not tasks:
        return out
    tq = ",".join("?" * len(tasks))
    if "transcripts" in cutoffs:
        before = cutoffs["transcripts"]
        ttypes = sorted(TRANSCRIPT_TYPES)
        out["transcript_events"] = con.execute(
            f"DELETE FROM events WHERE task_id IN ({tq}) AND ts < ? AND type IN ({','.join('?' * len(ttypes))})",
            (*tasks, before, *ttypes)).rowcount
    if "prompts" in cutoffs:
        before = cutoffs["prompts"]
        n = 0
        for eid, typ, data in con.execute(
                f"SELECT id, type, data FROM events WHERE task_id IN ({tq}) AND ts < ?", (*tasks, before)).fetchall():
            fields = PROMPT_FIELDS.get(typ or "")
            if not fields or not data:
                continue
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            changed = False
            for f in fields:
                v = obj.get(f)
                if v not in ("", None) and not (isinstance(v, dict) and v.get("redacted") == "prompt"):
                    obj[f] = prompt_stub(v)
                    changed = True
            if changed:
                con.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(obj), eid))
                n += 1
        con.execute(f"UPDATE tasks SET pending_message='' WHERE id IN ({tq})", tasks)
        for t in tasks:
            con.execute("DELETE FROM settings WHERE key=?", (f"mail:{t}",))
        out["prompt_events"] = n
    if "events" in cutoffs:
        before = cutoffs["events"]
        out["events"] = con.execute(f"DELETE FROM events WHERE task_id IN ({tq}) AND ts < ?",
                                    (*tasks, before)).rowcount
    if "evidence" in cutoffs:
        before = cutoffs["evidence"]
        n_rows = n_files = 0
        for t in tasks:   # whole tasks only: every row of the task is older than the date
            newest = con.execute("SELECT MAX(created_at) FROM evidence WHERE task_id=?", (t,)).fetchone()[0]
            if newest is None or newest >= before:
                continue
            n_rows += con.execute("DELETE FROM evidence WHERE task_id=?", (t,)).rowcount
            folder = p["evidence"] / t
            if folder.is_dir():
                n_files += _files(folder)
                shutil.rmtree(folder)
        out["evidence_rows"], out["evidence_files"] = n_rows, n_files
    return out


def _record(db: Path, result: dict[str, Any]) -> None:
    """One ``purge`` event with the counts (never the deleted content)."""
    if not db.exists():
        return
    s = Store(db)
    try:
        s.emit("purge", {k: v for k, v in result.items() if k != "tasks"} | {"tasks": len(result.get("tasks", []))},
               actor="user", reason="workgang data purge")
    finally:
        s.db.close()


# ==== retention (T101) ==========================================================================================
DAY = 86400.0
# [retention] setting per category; 0 = keep forever
RETENTION_KEYS = {"transcripts": "transcripts_days", "prompts": "prompts_days", "events": "events_days",
                  "evidence": "evidence_days", "uploads": "uploads_days"}


def _days(cfg: Any, key: str) -> float:
    try:
        return max(float(cfg.get(key) or 0), 0.0)
    except (TypeError, ValueError):
        return 0.0


def retention_cutoffs(cfg: Any, now: float | None = None) -> dict[str, float]:
    """Per category, the time before which a finished task's data is pruned. Categories kept forever are left out."""
    now = time.time() if now is None else now
    out = {}
    for cat, key in RETENTION_KEYS.items():
        days = _days(cfg, f"retention.{key}")
        if days > 0:
            out[cat] = now - days * DAY
    return out


def prune(repo: Path, cfg: Any, now: float | None = None) -> dict[str, Any]:
    """Apply the [retention] settings: each category at its own age, finished tasks only. No backup is taken here
    (the daily automatic backup is the restore point) and nothing is recorded: callers log one ``retention`` event.
    The database is only vacuumed when something was deleted."""
    cutoffs = retention_cutoffs(cfg, now)
    if not cutoffs:
        return {"cutoffs": {}, "deleted": {}}
    out = _purge(repo, cutoffs, no_backup=True, vacuum_always=False)
    out.pop("backups_kept", None)
    return {"cutoffs": cutoffs, **out}


def _backup_time(b: Path) -> float:
    try:
        return float(json.loads((b / "manifest.json").read_text(encoding="utf-8")).get("created_at") or 0)
    except (OSError, ValueError, AttributeError):
        return b.stat().st_mtime


def auto_backups(repo: Path) -> list[tuple[float, Path]]:
    """Automatic backups, newest first."""
    folder = paths(repo)["backups"]
    if not folder.is_dir():
        return []
    found = [(_backup_time(b), b) for b in folder.iterdir() if b.is_dir() and b.name.endswith("-auto")]
    return sorted(found, reverse=True)


def rotate_backups(repo: Path, keep: int, keep_days: float, now: float | None = None) -> int:
    """Delete automatic backups beyond the newest ``keep`` that are also older than ``keep_days``. Manual,
    pre-migration, pre-purge and pre-restore backups are never rotated."""
    now = time.time() if now is None else now
    n = 0
    for i, (ts, b) in enumerate(auto_backups(repo)):
        if i < max(keep, 0) or (keep_days > 0 and ts >= now - keep_days * DAY):
            continue
        shutil.rmtree(b, ignore_errors=True)
        n += 1
    return n


def housekeeping(repo: Path, cfg: Any, *, now: float | None = None, take_backup: bool = True) -> dict[str, Any]:
    """The daily job at `run`/`serve` start: an automatic backup when none is a day old (``backup.auto =
    "daily"``), rotation of automatic backups, then pruning by [retention]."""
    now = time.time() if now is None else now
    out: dict[str, Any] = {}
    p = paths(repo)
    if take_backup and str(cfg.get("backup.auto") or "off") == "daily" and p["db"].exists():
        newest = auto_backups(repo)
        if not newest or newest[0][0] < now - DAY + 600:   # ten minutes' slack for a daily start at the same time
            out["backup"] = str(backup(repo, "auto"))
    out["backups_rotated"] = rotate_backups(repo, int(cfg.get("backup.keep") or 0), _days(cfg, "backup.keep_days"),
                                            now)
    out.update(prune(repo, cfg, now))
    return out


def summary(result: dict[str, Any]) -> dict[str, Any]:
    """What a ``retention`` event records: counts and cutoffs, never content."""
    return {k: (len(v) if k == "tasks" else v) for k, v in result.items()}


def record_retention(repo: Path, result: dict[str, Any], reason: str) -> None:
    db = paths(repo)["db"]
    if not db.exists():
        return
    s = Store(db)
    try:
        s.emit("retention", summary(result), actor="user", reason=reason)
    finally:
        s.db.close()


# ==== reset =====================================================================================================
def reset(repo: Path, *, confirm: bool, no_backup: bool = False) -> dict[str, Any]:
    """Remove the project's runtime state: state.db and its WAL, evidence, uploads, STATUS.md, Workgang's
    worktrees and branches. The project stays initialised; tasks are read from their files again on the next run.
    Refuses unless ``confirm``."""
    if not confirm:
        raise DataError("this deletes all of Workgang's runtime state for this repository (tasks' progress, the "
                        "inbox, events, evidence); run again with --yes to confirm")
    from .gitops import BRANCH_PREFIX, Git
    from .config import Config
    repo = Path(repo).resolve()
    p = paths(repo)
    out: dict[str, Any] = {"removed": []}
    if not no_backup and (p["db"].exists() or p["evidence"].is_dir()):
        out["backup"] = str(backup(repo, "pre-reset"))
    cfg = Config.load(repo)
    wt = cfg.get("git.worktree_root") or None
    g = Git(repo, cfg.get("git.main_branch", "main"), Path(wt) if wt else None)
    try:
        listed = g.out("worktree", "list", "--porcelain")
    except Exception:   # noqa: BLE001 - not a git repository any more: nothing of ours to remove there
        listed = ""
    root = g.worktree_root.resolve() if g.worktree_root else None
    for line in listed.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):]).resolve()
            if root is not None and root in path.parents:
                g.run("worktree", "remove", "--force", str(path), check=False)
                out["removed"].append(str(path))
    g.run("worktree", "prune", check=False)
    refs = g.run("for-each-ref", "--format=%(refname)", f"refs/heads/{BRANCH_PREFIX}", "refs/workgang-wip/",
                 check=False).stdout.split()
    for ref in refs:
        g.run("update-ref", "-d", ref, check=False)
    out["refs"] = len(refs)
    for name in RUNTIME:
        f = p["dir"] / name
        if f.exists():
            f.unlink()
            out["removed"].append(str(f))
    for name in ("evidence", "uploads"):
        if p[name].is_dir():
            shutil.rmtree(p[name])
            out["removed"].append(str(p[name]))
    return out
