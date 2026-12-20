"""`workgang backup` and `workgang restore` (T99; design T98)."""
import json
import socket
import sqlite3
import threading
from pathlib import Path

import pytest
from conftest import git, run
from test_merge_ops import plan_of, restart

from workgang import backup, cli, faults, statesnap
from workgang.models import Status
from workgang.store import DB_VERSION, Store

FEATURE = "fake: write src/f.txt feature\nfake: commit add f"


def done_task(engine, title="A", body="fake: write a.txt A\nfake: commit add a"):
    t = engine.create_task(plan_of(engine).id, title, "build", body)
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    return t


def status_of(repo, task_id):
    s = Store(repo / ".workgang" / "state.db")
    try:
        t = s.task(task_id)
        return t.status if t else None
    finally:
        s.db.close()


@pytest.fixture(autouse=True)
def _disarm():
    faults.disarm()
    yield
    faults.disarm()


# ---- backup --------------------------------------------------------------------------------------------------
def test_backup_is_full_checked_and_listed(engine, repo):
    t = done_task(engine)
    engine.store.emit("assistant", {"text": "transcript line BK-7"}, task_id=t.id)
    (repo / ".workgang" / "evidence" / t.id).mkdir(parents=True, exist_ok=True)
    (repo / ".workgang" / "evidence" / t.id / "tests.log").write_text("ok\n")
    (repo / ".workgang" / "uploads").mkdir(exist_ok=True)
    (repo / ".workgang" / "uploads" / "shot.png").write_bytes(b"png")
    path, m = backup.create(repo)        # while the engine's connection is open, as under `serve`
    assert path.parent == backup.backup_root(repo) and path.name.endswith("-manual")
    assert m["mode"] == "full" and m["transcripts"] and m["db_version"] == DB_VERSION and m["main_sha"]
    assert set(m["files"]) == {f"evidence/{t.id}/tests.log", "uploads/shot.png"}
    assert statesnap.check(path) == m
    con = sqlite3.connect(str(path / "state.db"))
    assert con.execute("SELECT COUNT(*) FROM events WHERE data LIKE '%BK-7%'").fetchone()[0] == 1
    con.close()
    lean, m2 = backup.create(repo, reason="manual", transcripts=False)
    assert not m2["transcripts"] and m2["transcript_events_removed"] >= 1
    rows = backup.list_backups(repo)
    assert [r["path"] for r in rows][:2] == [str(lean), str(path)] and "manifest" in rows[0]
    with pytest.raises(backup.BackupError, match="not empty"):
        backup.create(repo, to=path)


def test_redacted_backup_and_backup_dir_setting(engine, repo, tmp_path):
    done_task(engine)
    engine.store.db.close()
    (repo / ".workgang" / "config.toml").write_text(
        (repo / ".workgang" / "config.toml").read_text() + '[backup]\ndir = "../synced"\n')
    path, m = backup.create(repo, redacted=True)
    assert path.parent == (repo.parent / "synced").resolve() and m["mode"] == "redacted" and m["files"] == {}


# ---- restore -------------------------------------------------------------------------------------------------
def test_restore_after_a_corrupted_database(engine, repo):
    t = done_task(engine)
    path, _ = backup.create(repo)
    engine.store.db.close()
    db = repo / ".workgang" / "state.db"
    db.write_bytes(b"this is not a database" * 100)
    out = backup.restore(repo, path)
    assert out.get("backup_raw") and (Path(out["backup"]) / "RAW-COPY.txt").exists()
    assert status_of(repo, t.id) == Status.DONE
    e2 = restart(engine)
    e2.recover()
    assert e2.store.task(t.id).status == Status.DONE
    assert e2.store.db.execute("SELECT COUNT(*) FROM events WHERE type='restore'").fetchone()[0] == 1


def test_restore_after_a_write_interrupted_mid_transaction(engine, repo, tmp_path):
    t = done_task(engine)
    path, _ = backup.create(repo)
    engine.store.db.close()
    # another process dies halfway through a transaction: its rows sit uncommitted in the WAL / journal
    con = sqlite3.connect(str(repo / ".workgang" / "state.db"), isolation_level=None)
    con.execute("BEGIN IMMEDIATE")
    con.execute("UPDATE tasks SET status='running' WHERE id=?", (t.id,))
    # the database and its WAL; not the -shm index, which SQLite rebuilds from the WAL (and Windows keeps locked)
    snapshot = {p.name: p.read_bytes() for p in (repo / ".workgang").glob("state.db*") if not p.name.endswith("-shm")}
    con.execute("ROLLBACK")
    con.close()
    for name, data in snapshot.items():   # the files exactly as the dead process left them
        (repo / ".workgang" / name).write_bytes(data)
    out = backup.restore(repo, path)
    assert "backup" in out
    assert status_of(repo, t.id) == Status.DONE


def test_a_newer_schema_or_a_bad_checksum_is_refused_and_nothing_changes(engine, repo):
    t = done_task(engine)
    path, m = backup.create(repo)
    engine.store.db.close()
    before = (repo / ".workgang" / "state.db").read_bytes()

    newer = json.loads((path / "manifest.json").read_text())
    newer["db_version"] = DB_VERSION + 1
    (path / "manifest.json").write_text(json.dumps(newer))
    with pytest.raises(backup.BackupError, match="newer Workgang"):
        backup.restore(repo, path)
    (path / "manifest.json").write_text(json.dumps(m))

    data = bytearray((path / "state.db").read_bytes())
    data[-1] ^= 0xFF
    (path / "state.db").write_bytes(bytes(data))
    with pytest.raises(backup.BackupError, match="checksum"):
        backup.restore(repo, path)
    (path / "state.db").write_bytes(bytes(data[:-1]) + bytes([data[-1] ^ 0xFF]))

    (path / "evidence").mkdir(exist_ok=True)
    m2 = dict(m, files={"evidence/x.log": {"bytes": 3, "sha256": "0" * 64}})
    (path / "manifest.json").write_text(json.dumps(m2))
    with pytest.raises(backup.BackupError, match="missing"):
        backup.restore(repo, path)

    assert (repo / ".workgang" / "state.db").read_bytes() == before            # nothing was replaced
    assert [r for r in backup.list_backups(repo) if r["name"].endswith("pre-restore")] == []
    assert status_of(repo, t.id) == Status.DONE


def test_restore_refuses_while_serve_is_running(engine, repo):
    done_task(engine)
    path, _ = backup.create(repo)
    engine.store.db.close()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]
    stop = threading.Event()

    def accept():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                srv.accept()[0].close()
            except OSError:
                pass
    th = threading.Thread(target=accept, daemon=True)
    th.start()
    try:
        backup.mark_serving(repo, "127.0.0.1", port, 4242)
        with pytest.raises(backup.BackupError, match="serve.*running"):
            backup.restore(repo, path)
    finally:
        stop.set()
        th.join()
        srv.close()
    assert backup.restore(repo, path)["restored"] == str(path)   # a stale marker (nothing answering) is ignored


def test_backup_taken_during_a_merge_restores_to_a_state_recover_reconciles(engine, repo, tmp_path):
    t = engine.create_task(plan_of(engine).id, "Feature", "build", FEATURE)
    taken = {}

    def snap(ctx):   # main has just moved by the compare-and-swap; nothing is recorded yet
        taken["path"] = backup.create(repo, reason="manual")[0]
    with faults.armed("land.after_cas", action=snap):
        run(engine.wait_idle())
    assert "path" in taken
    landed = git(repo, "rev-parse", "main")
    s = Store(taken["path"] / "state.db")
    assert s.merge_ops(open_only=True), "the backup should hold the open merge operation"
    s.db.close()
    engine.store.db.close()
    backup.restore(repo, taken["path"])
    e2 = restart(engine)
    e2.recover()
    run(e2.wait_idle())
    assert e2.store.task(t.id).status == Status.DONE and not e2.store.merge_ops(open_only=True)
    assert git(repo, "merge-base", "--is-ancestor", landed, "main") == ""     # what landed is still on main
    assert git(repo, "log", "--format=%s", "main").count("add f") == 1    # landed once, not twice
    assert (repo / "src" / "f.txt").read_text().strip() == "feature"


def test_cli_backup_list_and_restore(engine, repo, capsys):
    done_task(engine)
    engine.store.db.close()
    cli.main(["backup", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert "backup written to" in out and "private" in out
    cli.main(["backup", "--repo", str(repo), "--list", "--json"])
    (row,) = json.loads(capsys.readouterr().out)
    cli.main(["restore", row["path"], "--repo", str(repo)])
    assert "restored" in capsys.readouterr().out
    with pytest.raises(SystemExit) as ex:
        cli.main(["restore", str(repo / "nowhere"), "--repo", str(repo)])
    assert ex.value.code == 2


def test_purge_and_auto_backups_use_the_same_format(engine, repo):
    from workgang import datacmd
    done_task(engine)
    engine.store.db.close()
    out = datacmd.purge(repo, 0, ["transcripts"])
    assert statesnap.check(Path(out["backup"]))["reason"] == "pre-purge"
