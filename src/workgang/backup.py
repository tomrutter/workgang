"""`workgang backup` and `workgang restore` (T99; design T98).

A backup is a full :mod:`statesnap` snapshot: ``state.db`` copied with SQLite's backup API (consistent while `serve`
or `run` writes), ``evidence/`` and ``uploads/``, and a manifest with a checksum for every file. Backups live in
``<git dir>/workgang-backups/<stamp>-<reason>/`` unless ``backup.dir`` or ``--to`` says otherwise. Committed files
(config, goals, plans, tasks, reviews, context) are never in a backup: git has them.

Restore checks the manifest, the checksums and the schema level before it replaces anything, refuses while
`workgang serve` runs, and first takes a ``pre-restore`` backup of the current state (a raw copy when the current
database is too damaged to read). A backup from an older Workgang is migrated when the database is next opened, as
any older database is.
"""
from __future__ import annotations

import datetime as _dt
import json
import shutil
import socket
import sqlite3
from pathlib import Path
from typing import Any

from . import statesnap
from .store import backup_dir_for

SERVE_MARKER = "state.db-serve"   # `workgang serve` writes it while running (gitignored as state.db-*)


class BackupError(Exception):
    pass


def _wdir(repo: Path) -> Path:
    return Path(repo).resolve() / ".workgang"


def backup_root(repo: Path, cfg: Any = None) -> Path:
    """Where backups go: ``backup.dir`` (relative to the repository) or ``<git dir>/workgang-backups``."""
    if cfg is None:
        from .config import Config
        try:
            cfg = Config.load(Path(repo).resolve())
        except Exception:   # noqa: BLE001 - an unreadable config must not stop a backup
            cfg = None
    chosen = str(cfg.get("backup.dir") or "") if cfg is not None else ""
    if chosen:
        p = Path(chosen).expanduser()
        return p if p.is_absolute() else Path(repo).resolve() / p
    return backup_dir_for(_wdir(repo) / "state.db")


def _main_sha(repo: Path) -> str:
    from .gitops import Git
    try:
        return Git(Path(repo).resolve()).out("rev-parse", "HEAD")
    except Exception:   # noqa: BLE001 - no commits yet, or not a git repository
        return ""


def create(repo: Path, *, to: Path | None = None, reason: str = "manual", transcripts: bool = True,
           redacted: bool = False, cfg: Any = None) -> tuple[Path, dict[str, Any]]:
    """Take a backup. Returns its folder and manifest. ``redacted``: the CI snapshot's rules (no transcripts,
    secrets and prompt bodies redacted, no evidence or uploads), for a copy that leaves the machine."""
    w = _wdir(repo)
    db = w / "state.db"
    if not db.exists():
        raise BackupError(f"nothing to back up: no {db}")
    if to is None:
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        to = backup_root(repo, cfg) / f"{stamp}-{reason}"
    to = Path(to).resolve()
    if to.exists() and any(to.iterdir()):
        raise BackupError(f"{to} is not empty")
    extra = {"reason": reason, "main_sha": _main_sha(repo)}
    try:
        if redacted:
            from .config import Config
            from .redact import Redactor
            manifest = statesnap.save(db, to, Redactor.from_env(cfg=cfg or Config.load(Path(repo).resolve())),
                                      extra=extra)
        else:
            manifest = statesnap.save(db, to, mode="full", transcripts=transcripts,
                                      files={"evidence": w / "evidence", "uploads": w / "uploads"}, extra=extra)
    except (statesnap.SnapshotError, sqlite3.DatabaseError) as e:
        shutil.rmtree(to, ignore_errors=True)
        raise BackupError(f"backup failed: {e}") from e
    return to, manifest


def _raw_copy(repo: Path, reason: str, cfg: Any = None) -> Path:
    """A plain file copy of the runtime state, for a database too damaged for the backup API."""
    w = _wdir(repo)
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest = backup_root(repo, cfg) / f"{stamp}-{reason}"
    dest.mkdir(parents=True)
    for name in ("state.db", "state.db-wal", "state.db-shm"):
        if (w / name).exists():
            shutil.copy2(w / name, dest / name)
    for name in ("evidence", "uploads"):
        if (w / name).is_dir():
            shutil.copytree(w / name, dest / name)
    (dest / "RAW-COPY.txt").write_text("A plain copy of a database Workgang couldn't read; `workgang restore` "
                                       "can't use it, but the files are here as they were.\n",
                                       encoding="utf-8", newline="\n")
    return dest


def list_backups(repo: Path, cfg: Any = None) -> list[dict[str, Any]]:
    """Every backup in the backups folder, newest first, with its manifest (or why it can't be used)."""
    root = backup_root(repo, cfg)
    out: list[dict[str, Any]] = []
    if not root.is_dir():
        return out
    for d in sorted((p for p in root.iterdir() if p.is_dir()), reverse=True):
        row: dict[str, Any] = {"path": str(d), "name": d.name}
        mf = d / statesnap.MANIFEST_NAME
        try:
            row["manifest"] = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            row["problem"] = "raw copy" if (d / "RAW-COPY.txt").exists() else "no readable manifest"
        out.append(row)
    for f in sorted(root.glob("state-v*.db"), reverse=True):   # pre-migration copies (store.backup_db)
        out.append({"path": str(f), "name": f.name, "problem": "pre-migration copy of state.db (no manifest)"})
    return out


def serve_running(repo: Path) -> dict[str, Any] | None:
    """The marker of a `workgang serve` that is still answering on its port, else None (a stale marker left by
    a crash doesn't count)."""
    mf = _wdir(repo) / SERVE_MARKER
    try:
        info = json.loads(mf.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    host = str(info.get("host") or "127.0.0.1")
    host = "127.0.0.1" if host in ("0.0.0.0", "", "localhost") else ("::1" if host == "::" else host)
    try:
        with socket.create_connection((host, int(info.get("port") or 0)), timeout=1):
            return info
    except (OSError, ValueError):
        return None


def mark_serving(repo: Path, host: str, port: int, pid: int) -> Path:
    mf = _wdir(repo) / SERVE_MARKER
    mf.write_text(json.dumps({"pid": pid, "host": host, "port": port}) + "\n", encoding="utf-8", newline="\n")
    return mf


def restore(repo: Path, source: Path, *, cfg: Any = None, no_backup: bool = False) -> dict[str, Any]:
    """Replace the runtime state with the backup in ``source``, after checking it. Returns what happened."""
    source = Path(source).resolve()
    if (running := serve_running(repo)) is not None:
        raise BackupError(f"`workgang serve` is running (pid {running.get('pid')}, port {running.get('port')}); "
                          "stop it first")
    try:
        manifest = statesnap.check(source)
    except statesnap.SnapshotError as e:
        raise BackupError(f"won't restore {source}: {e}") from e
    w = _wdir(repo)
    out: dict[str, Any] = {"restored": str(source), "manifest": manifest}
    if not no_backup and (w / "state.db").exists():
        try:
            out["backup"] = str(create(repo, reason="pre-restore", cfg=cfg)[0])
        except BackupError:
            out["backup"] = str(_raw_copy(repo, "pre-restore", cfg))
            out["backup_raw"] = True
    statesnap.restore(source, w / "state.db", keep_bak=False,
                      files_root=w if manifest.get("mode") == "full" else None)
    from .store import Store
    s = Store(w / "state.db")   # migrates a backup from an older Workgang, as for any older database
    try:
        s.emit("restore", {"from": source.name, "reason": manifest.get("reason", ""),
                           "db_version": manifest.get("db_version"), "workgang": manifest.get("workgang"),
                           "created_at": manifest.get("created_at")}, actor="user", reason="workgang restore")
    finally:
        s.db.close()
    return out


def describe(manifest: dict[str, Any]) -> str:
    when = _dt.datetime.fromtimestamp(float(manifest.get("created_at") or 0)).strftime("%Y-%m-%d %H:%M")
    files = manifest.get("files") or {}
    size = int(manifest.get("bytes") or 0) + sum(int(m.get("bytes") or 0) for m in files.values())
    what = ("redacted (no transcripts)" if manifest.get("mode") == "redacted" else
            "with transcripts" if manifest.get("transcripts") else "without transcripts")
    return (f"{when}  {manifest.get('reason', '?'):<12} Workgang {manifest.get('workgang', '?')}, database "
            f"v{manifest.get('db_version', '?')}, {what}, {len(files)} file(s), {size:,} bytes")
