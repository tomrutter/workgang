"""State snapshots: a copy of ``state.db`` safe to keep between CI runs (G2, T67). G3's backup work (T99) builds on it.

A snapshot is a folder with ``state.db`` and ``manifest.json``. The copy is made with SQLite's backup API, so it is
consistent while another process is writing. Then the agent transcript events are deleted, secrets and prompt bodies
in the remaining events are redacted, and the file is vacuumed so deleted text doesn't linger in free pages.
Task state that a later run needs (status, pending answers, the inbox, merge operations, evidence, the ledger) is
kept as it is. Encryption is the action's job (openssl), so these are plain files.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import __version__
from .redact import Redactor, redact_export
from .store import DB_VERSION
from .timeline import TRANSCRIPT_TYPES

DB_NAME, MANIFEST_NAME = "state.db", "manifest.json"
FORMAT = 1


class SnapshotError(Exception):
    pass


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def save(db_path: Path | str, out_dir: Path, redactor: Redactor | None = None) -> dict[str, Any]:
    """Write a stripped, redacted snapshot of ``db_path`` into ``out_dir``. Returns the manifest."""
    db_path = Path(db_path)
    if not db_path.exists():
        raise SnapshotError(f"no state database at {db_path}")
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / DB_NAME
    tmp = out_dir / (DB_NAME + ".tmp")
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(str(db_path))
    dst = sqlite3.connect(str(tmp))
    try:
        src.backup(dst)
    finally:
        src.close()
    try:
        removed = _strip(dst, redactor or Redactor.from_env())
        version = int(dst.execute("PRAGMA user_version").fetchone()[0])
        dst.commit()
        dst.execute("VACUUM")
    finally:
        dst.close()
    tmp.replace(dest)
    manifest = {"format": FORMAT, "workgang": __version__, "db_version": version, "sha256": _sha256(dest),
                "bytes": dest.stat().st_size, "created_at": time.time(), "transcript_events_removed": removed}
    (out_dir / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    return manifest


_EVENT_TRIGGERS = {name: sql for name, sql in [
    ("events_no_update", "CREATE TRIGGER events_no_update BEFORE UPDATE ON events "
                         "BEGIN SELECT RAISE(ABORT, 'events are append-only'); END"),
    ("events_no_delete", "CREATE TRIGGER events_no_delete BEFORE DELETE ON events "
                         "BEGIN SELECT RAISE(ABORT, 'events are append-only'); END")]}


def _strip(con: sqlite3.Connection, redactor: Redactor) -> int:
    """Edit the copy only: the live event log stays append-only. The copy's triggers are lifted for the edit and put
    back (from the database's own definitions) before it is saved."""
    saved = dict(con.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name='events'"))
    for name in saved:
        con.execute(f'DROP TRIGGER "{name}"')
    try:
        return _strip_events(con, redactor)
    finally:
        for name, sql in (saved or _EVENT_TRIGGERS).items():
            con.execute(sql)


def _strip_events(con: sqlite3.Connection, redactor: Redactor) -> int:
    marks = ",".join("?" * len(TRANSCRIPT_TYPES))
    removed = con.execute(f"DELETE FROM events WHERE type IN ({marks})", sorted(TRANSCRIPT_TYPES)).rowcount
    rows = con.execute("SELECT id, type, data FROM events").fetchall()
    for eid, etype, data in rows:
        try:
            obj = json.loads(data) if data else None
        except ValueError:
            obj = data
        clean = redact_export({"type": etype or "", "data": obj}, prompts=False, redactor=redactor)["data"]
        new = json.dumps(clean) if not isinstance(clean, str) else clean
        if new != data:
            con.execute("UPDATE events SET data=? WHERE id=?", (new, eid))
    return max(0, removed)


def check(snap_dir: Path) -> dict[str, Any]:
    """The manifest of a valid snapshot. Raises SnapshotError if it is missing, damaged or too new."""
    mf, db = snap_dir / MANIFEST_NAME, snap_dir / DB_NAME
    if not mf.exists() or not db.exists():
        raise SnapshotError(f"no snapshot in {snap_dir}")
    try:
        manifest = json.loads(mf.read_text(encoding="utf-8"))
    except ValueError as e:
        raise SnapshotError(f"unreadable manifest: {e}") from e
    if int(manifest.get("format", 0)) > FORMAT:
        raise SnapshotError(f"snapshot format {manifest.get('format')} is newer than this Workgang understands")
    if int(manifest.get("db_version", 0)) > DB_VERSION:
        raise SnapshotError(f"snapshot was made by a newer Workgang (database version {manifest.get('db_version')}, "
                            f"this one knows {DB_VERSION}); upgrade Workgang")
    if _sha256(db) != manifest.get("sha256"):
        raise SnapshotError("snapshot checksum doesn't match its manifest")
    return manifest


def restore(snap_dir: Path, db_path: Path | str) -> dict[str, Any]:
    """Put a checked snapshot in place of ``db_path``, keeping the current database as ``state.db-bak``
    (gitignored with the other ``state.db-*`` files)."""
    manifest = check(snap_dir)
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        shutil.copy2(db_path, db_path.with_name(db_path.name + "-bak"))
    for suffix in ("-wal", "-shm"):
        db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
    tmp = db_path.with_name(db_path.name + "-restore")
    shutil.copy2(snap_dir / DB_NAME, tmp)
    tmp.replace(db_path)
    return manifest
