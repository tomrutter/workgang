"""State snapshots for keeping state between CI runs (G2, T67)."""
import json
import threading
from pathlib import Path

import pytest

from conftest import run

from workgang import statesnap
from workgang.cli import main
from workgang.engine import Engine
from workgang.models import Mode, Status
from workgang.redact import Redactor
from workgang.runner.fake import FakeRunner
from workgang.store import DB_VERSION, Store

CANARY = "canary-7f3e-transcript-text"
SECRET = "sk-ant-api03-SECRETSECRETSECRETSECRET"


def plan_of(engine):
    g = engine.create_goal("Ship it", auto_plan=False)
    return engine.create_plan(g.id, "Main plan", with_planner=False)


def test_save_strips_transcripts_and_secrets_and_keeps_task_state(engine, tmp_path):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Ask", "build", "fake: ask Which colour?")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.NEEDS_INPUT
    engine.store.emit("assistant", {"text": CANARY}, task_id=t.id)
    engine.store.emit("run_start", {"message": f"briefing {CANARY}"}, task_id=t.id)
    engine.store.emit("warning", {"text": f"key {SECRET}"}, task_id=t.id)
    snap = tmp_path / "snap"
    m = statesnap.save(engine.store.path, snap, Redactor({"env:ANTHROPIC_API_KEY": SECRET}))
    assert m["db_version"] == DB_VERSION and m["transcript_events_removed"] >= 1
    raw = (snap / "state.db").read_bytes()
    assert CANARY.encode() not in raw and SECRET.encode() not in raw
    s2 = Store(snap / "state.db")
    assert s2.task(t.id).status == Status.NEEDS_INPUT
    assert [i.task_id for i in s2.inbox()] == [t.id]
    with pytest.raises(Exception, match="append-only"):   # the snapshot's event log is append-only again
        s2.db.execute("DELETE FROM events")


def test_save_while_a_writer_is_busy_then_restore_and_continue(engine, repo, tmp_path):
    p = plan_of(engine)
    stop = threading.Event()

    def writer():
        while not stop.is_set():
            engine.store.emit("warning", {"text": "busy"})
    th = threading.Thread(target=writer)
    th.start()
    try:
        t = engine.create_task(p.id, "Build", "build", "fake: write a.txt a\nfake: commit a")
        snap = tmp_path / "snap"
        statesnap.save(engine.store.path, snap)
    finally:
        stop.set()
        th.join()
    statesnap.check(snap)
    db = Path(engine.store.path)
    engine.store.db.close()
    statesnap.restore(snap, db)
    assert db.with_name("state.db-bak").exists()
    e2 = Engine(repo, runner=FakeRunner())
    e2.sync_from_files()
    e2.set_mode(Mode.UNATTENDED)
    run(e2.wait_idle())
    assert e2.store.task(t.id).status == Status.DONE


def test_check_refuses_a_bad_checksum_a_newer_database_and_a_missing_snapshot(engine, tmp_path):
    snap = tmp_path / "snap"
    statesnap.save(engine.store.path, snap)
    mf = snap / "manifest.json"
    m = json.loads(mf.read_text())
    mf.write_text(json.dumps({**m, "sha256": "0" * 64}))
    with pytest.raises(statesnap.SnapshotError, match="checksum"):
        statesnap.check(snap)
    mf.write_text(json.dumps({**m, "db_version": DB_VERSION + 1}))
    with pytest.raises(statesnap.SnapshotError, match="newer"):
        statesnap.restore(snap, tmp_path / "x" / "state.db")
    assert not (tmp_path / "x" / "state.db").exists()
    with pytest.raises(statesnap.SnapshotError, match="no snapshot"):
        statesnap.check(tmp_path / "nothing")


def test_state_command_save_check_restore(engine, repo, tmp_path, capsys):
    snap = tmp_path / "snap"
    main(["state", "save", str(snap), "--repo", str(repo)])
    main(["state", "check", str(snap), "--repo", str(repo), "--json"])
    assert json.loads(capsys.readouterr().out.split("\n", 1)[1])["db_version"] == DB_VERSION
    with pytest.raises(SystemExit) as ex:
        main(["state", "check", str(tmp_path / "missing"), "--repo", str(repo)])
    assert ex.value.code == 1
