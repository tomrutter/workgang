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


def _strip(con: sqlite3.Connection, redactor: Redactor) -> int:
    """Rebuild the copy's event log from the kept, redacted rows. Only the copy is touched: the live log stays
    append-only, and no event row is ever updated or deleted in place. Returns how many transcript events were
    left out."""
    master = con.execute("SELECT type, name, sql FROM sqlite_master WHERE tbl_name='events' AND sql IS NOT NULL")
    objects = [(t, n, sql) for t, n, sql in master]
    table_sql = next(sql for t, n, sql in objects if t == "table")
    for t, name, _ in objects:
        if t == "trigger":
            con.execute(f'DROP TRIGGER "{name}"')
    con.execute("ALTER TABLE events RENAME TO _events_src")
    for t, name, _ in objects:
        if t == "index":
            con.execute(f'DROP INDEX "{name}"')
    con.execute(table_sql)
    cols = [r[1] for r in con.execute("PRAGMA table_info(_events_src)")]
    data_at, type_at = cols.index("data"), cols.index("type")
    insert = f"INSERT INTO events ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
    removed = 0
    for row in con.execute(f"SELECT {','.join(cols)} FROM _events_src ORDER BY id").fetchall():
        row = list(row)
        if row[type_at] in TRANSCRIPT_TYPES:
            removed += 1
            continue
        data = row[data_at]
        try:
            obj = json.loads(data) if data else None
        except ValueError:
            obj = data
        clean = redact_export({"type": row[type_at] or "", "data": obj}, prompts=False, redactor=redactor)["data"]
        row[data_at] = clean if isinstance(clean, str) or clean is None else json.dumps(clean)
        con.execute(insert, row)
    con.execute("DROP TABLE _events_src")
    for t, _, sql in objects:
        if t in ("index", "trigger"):
            con.execute(sql)
    return removed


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
