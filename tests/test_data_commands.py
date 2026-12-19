"""`workgang data` inspect, export, purge and reset (T100; design T98)."""
import json
import time

import pytest
from conftest import git, run

from workgang import cli, datacmd
from workgang.models import Status
from workgang.store import Store, backup_dir_for

CANARY = "CANARY-7f3a9e-do-not-keep"


def finished_task(engine):
    g = engine.create_goal("Ship it", auto_plan=False)
    p = engine.create_plan(g.id, "Main plan", with_planner=False)
    t = engine.create_task(p.id, "A", "build", "fake: write a.txt A\nfake: commit add a")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    return t


def plant(engine, task_id):
    """The canary in a transcript event, a prompt-bearing event, a note event and a queued message."""
    s = engine.store
    s.emit("assistant", {"text": f"I will now print {CANARY}"}, task_id=task_id)
    s.emit("user_message", {"text": f"please use {CANARY}"}, task_id=task_id)
    s.emit("warning", {"text": f"saw {CANARY} in the logs"}, task_id=task_id)
    s.set_setting(f"mail:{task_id}", [f"queued {CANARY}"])


def files_holding(root, needle):
    hits = []
    for f in root.rglob("*"):
        if f.is_file():
            try:
                if needle.encode() in f.read_bytes():
                    hits.append(f)
            except OSError:
                pass
    return hits


def test_purge_leaves_no_trace_in_any_file(engine, repo):
    t = finished_task(engine)
    plant(engine, t.id)
    # an older backup holds the canary too (a pre-migration copy, say)
    datacmd.backup(repo, "manual")
    engine.store.db.close()
    wg, backups = repo / ".workgang", backup_dir_for(repo / ".workgang" / "state.db")
    assert files_holding(wg, CANARY) and files_holding(backups, CANARY)

    out = datacmd.purge(repo, time.time() + 60, task=t.id, backups=True, no_backup=True)
    assert out["deleted"]["transcript_events"] >= 1 and out["deleted"]["events"] >= 2
    assert out["deleted"]["backups"] >= 1
    assert files_holding(wg, CANARY) == [], "purged text survived in .workgang/ (state.db, -wal, free pages?)"
    assert not backups.exists() or files_holding(backups, CANARY) == []
    wal = wg / "state.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0 or CANARY.encode() not in wal.read_bytes()

    s = Store(wg / "state.db")
    try:   # the log is append-only again, and the purge itself is on record (counts, never content)
        with pytest.raises(Exception, match="append-only"):
            s.db.execute("DELETE FROM events")
        triggers = {r[0] for r in s.db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        assert {"events_no_update", "events_no_delete", "evidence_no_update", "evidence_no_delete"} <= triggers
        (rec,) = s.db.execute("SELECT data FROM events WHERE type='purge'").fetchall()
        assert CANARY not in rec[0] and json.loads(rec[0])["tasks"] == 1
        assert s.task(t.id).status == Status.DONE      # the task itself stays
    finally:
        s.db.close()


def test_purge_takes_a_backup_first_and_says_backups_remain(engine, repo):
    t = finished_task(engine)
    plant(engine, t.id)
    engine.store.db.close()
    out = datacmd.purge(repo, time.time() + 60, ["transcripts"])
    assert "pre-purge" in out["backup"] and out["backups_kept"] >= 1
    assert files_holding(repo / ".workgang", CANARY)       # only transcripts went: other events stay
    s = Store(repo / ".workgang" / "state.db")
    try:
        assert not [e for e in s.events(t.id, limit=100000) if e["type"] == "assistant"]
        assert [e for e in s.events(t.id, limit=100000) if e["type"] == "warning"]
    finally:
        s.db.close()


def test_purge_spares_open_tasks_newer_data_and_committed_files(engine, repo):
    g = engine.create_goal("G", auto_plan=False)
    p = engine.create_plan(g.id, "P", with_planner=False)
    t = engine.create_task(p.id, "Asks", "build", "fake: ask Q?")
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.NEEDS_INPUT
    engine.store.emit("assistant", {"text": CANARY}, task_id=t.id)
    engine.store.db.close()
    committed = git(repo, "ls-files").split()
    out = datacmd.purge(repo, time.time() + 60, no_backup=True)
    assert out["tasks"] == [] and out["deleted"] == {}
    assert files_holding(repo / ".workgang", CANARY)          # an open task's data is kept
    assert git(repo, "ls-files").split() == committed and git(repo, "status", "--porcelain") == ""
    with pytest.raises(datacmd.DataError, match="not finished"):
        datacmd.purge(repo, time.time() + 60, task=t.id, no_backup=True)
    with pytest.raises(datacmd.DataError, match="unknown category"):
        datacmd.purge(repo, time.time(), ["everything"], no_backup=True)


def test_prompts_category_stubs_bodies_and_evidence_goes_by_whole_task(engine, repo):
    t = finished_task(engine)
    plant(engine, t.id)
    engine.store.db.close()
    datacmd.purge(repo, time.time() + 60, ["prompts"], no_backup=True)
    s = Store(repo / ".workgang" / "state.db")
    try:
        um = [e for e in s.events(t.id, limit=100000) if e["type"] == "user_message"][-1]
        assert um["data"]["text"]["redacted"] == "prompt"
        assert s.get_setting(f"mail:{t.id}", None) is None
    finally:
        s.db.close()
    # evidence: none recorded for this task (no acceptance checks), so nothing to remove, and nothing breaks
    out = datacmd.purge(repo, time.time() + 60, ["evidence"], no_backup=True)
    assert out["deleted"]["evidence_rows"] == 0


def test_inspect_reports_categories(engine, repo):
    t = finished_task(engine)
    plant(engine, t.id)
    (repo / ".workgang" / "uploads").mkdir(exist_ok=True)
    (repo / ".workgang" / "uploads" / "f.txt").write_text("hello")
    engine.store.db.close()
    info = datacmd.inspect(repo)
    c = info["categories"]
    assert c["transcripts"]["events"] >= 1 and c["events"]["events"] >= 1 and c["prompts"]["events"] >= 1
    assert c["tasks"]["done"] == 1 and c["uploads"] == {"files": 1, "bytes": 5}
    assert "state.db" in info["files"]
    text = datacmd.render_inspect(info)
    assert "transcripts" in text and "backups" in text


def test_export_redacts_and_leaves_transcripts_out_unless_asked(engine, repo, tmp_path, monkeypatch):
    t = finished_task(engine)
    plant(engine, t.id)
    engine.store.emit("warning", {"text": "token sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"}, task_id=t.id)
    engine.store.db.close()
    out = datacmd.export(repo, tmp_path / "x")
    assert set(out["files"]) == {"plans.json", "events.json", "evidence.json", "usage.json"}
    events = json.loads((tmp_path / "x" / "events.json").read_text())
    assert events["transcripts"] == "left out"
    assert not [e for e in events["events"] if e["type"] == "assistant"]
    blob = (tmp_path / "x" / "events.json").read_text()
    assert "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789" not in blob
    assert f"please use {CANARY}" not in blob                    # prompt bodies are stubs by default
    plans = json.loads((tmp_path / "x" / "plans.json").read_text())
    assert [x["id"] for x in plans["tasks"]] == [t.id]
    out = datacmd.export(repo, tmp_path / "y", transcripts=True)
    events = json.loads((tmp_path / "y" / "events.json").read_text())
    assert [e for e in events["events"] if e["type"] == "assistant"]


def test_reset_refuses_without_confirmation_then_removes_runtime_state(engine, repo, capsys):
    t = finished_task(engine)
    plant(engine, t.id)
    engine.store.db.close()
    committed = git(repo, "ls-files").split()
    with pytest.raises(SystemExit) as ex:
        cli.main(["data", "reset", "--repo", str(repo)])
    assert ex.value.code == 2 and "--yes" in capsys.readouterr().err
    assert (repo / ".workgang" / "state.db").exists()

    cli.main(["data", "reset", "--repo", str(repo), "--yes"])
    wg = repo / ".workgang"
    assert not (wg / "state.db").exists() and not (wg / "evidence").exists()
    assert git(repo, "ls-files").split() == committed                       # plans, tasks, config untouched
    assert not [b for b in git(repo, "branch", "--format=%(refname:short)").split() if b.startswith("workgang/")]
    backups = list(backup_dir_for(wg / "state.db").iterdir())
    assert any("pre-reset" in b.name for b in backups)                      # offered by default
    # the project still works: tasks come back from their files
    from workgang.engine import Engine
    e2 = Engine(repo)
    try:
        e2.sync_from_files()
        assert e2.store.task(t.id) is not None
    finally:
        e2.store.db.close()


def test_cli_inspect_and_purge_need_their_arguments(engine, repo, capsys):
    finished_task(engine)
    engine.store.db.close()
    cli.main(["data", "inspect", "--repo", str(repo)])
    assert "Runtime data for" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["data", "purge", "--repo", str(repo)])
    with pytest.raises(SystemExit) as ex:
        cli.main(["data", "purge", "--repo", str(repo), "--before", "yesterday"])
    assert ex.value.code == 2


# ---- retention (T101) ----------------------------------------------------------------------------------------
DAY = datacmd.DAY


class Cfg(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def retention(**over):
    base = {"retention.transcripts_days": 30, "retention.prompts_days": 90, "retention.events_days": 0,
            "retention.evidence_days": 90, "retention.uploads_days": 90,
            "backup.auto": "daily", "backup.keep": 10, "backup.keep_days": 7}
    return Cfg({**base, **{k.replace("__", "."): v for k, v in over.items()}})


def state(repo, task_id):
    s = Store(repo / ".workgang" / "state.db")
    try:
        types = [e["type"] for e in s.events(task_id, limit=100000)]
        um = [e for e in s.events(task_id, limit=100000) if e["type"] == "user_message"]
        evidence = s.db.execute("SELECT COUNT(*) FROM evidence WHERE task_id=?", (task_id,)).fetchone()[0]
        return {"assistant": "assistant" in types, "warning": "warning" in types,
                "prompt": bool(um) and not isinstance(um[-1]["data"]["text"], dict),
                "evidence": evidence, "events": len(types)}
    finally:
        s.db.close()


def test_each_category_is_pruned_at_its_own_age_and_the_others_are_untouched(engine, repo):
    t = finished_task(engine)
    plant(engine, t.id)
    now = time.time()
    engine.store.db.execute(
        "INSERT INTO evidence (task_id, check_id, check_version, kind, sha, status, created_at) "
        "VALUES (?, 'tests', '1', 'command', 'abc', 'passed', ?)", (t.id, now))
    (repo / ".workgang" / "evidence" / t.id).mkdir(parents=True, exist_ok=True)
    (repo / ".workgang" / "evidence" / t.id / "tests.log").write_text("ok\n")
    up = repo / ".workgang" / "uploads" / "shot.png"
    up.parent.mkdir(parents=True, exist_ok=True)
    up.write_bytes(b"png")
    engine.store.db.close()
    cfg = retention()
    before = state(repo, t.id)
    assert before["assistant"] and before["prompt"] and before["evidence"] == 1

    out = datacmd.prune(repo, cfg, now=now + 10 * DAY)        # nothing is due yet
    assert not any(out["deleted"].values()) and state(repo, t.id) == before

    out = datacmd.prune(repo, cfg, now=now + 31 * DAY)        # transcripts only (30 days)
    after = state(repo, t.id)
    assert out["deleted"]["transcript_events"] >= 1 and not after["assistant"]
    assert after["prompt"] and after["warning"] and after["evidence"] == 1 and up.exists()

    # prompts, evidence and uploads at 90 days; other event metadata stays forever (events_days = 0)
    out = datacmd.prune(repo, cfg, now=now + 89 * DAY)
    assert up.exists() and state(repo, t.id)["prompt"] and state(repo, t.id)["evidence"] == 1
    out = datacmd.prune(repo, cfg, now=now + 91 * DAY)
    after = state(repo, t.id)
    assert not after["prompt"] and after["evidence"] == 0 and not up.exists()
    assert not (repo / ".workgang" / "evidence" / t.id).exists()
    assert after["warning"] and out["deleted"].get("events") is None

    out = datacmd.prune(repo, retention(retention__events_days=100), now=now + 101 * DAY)
    assert out["deleted"]["events"] >= 1 and state(repo, t.id)["events"] == 0
    s = Store(repo / ".workgang" / "state.db")
    try:
        assert s.task(t.id).status == Status.DONE                       # the task itself is never pruned
        assert s.db.execute("SELECT COUNT(*) FROM events WHERE type='purge'").fetchone()[0] == 0
    finally:
        s.db.close()
    assert git(repo, "status", "--porcelain") == ""                     # nor any committed file


def test_retention_spares_open_tasks_and_zero_means_forever(engine, repo):
    g = engine.create_goal("G", auto_plan=False)
    p = engine.create_plan(g.id, "P", with_planner=False)
    t = engine.create_task(p.id, "Asks", "build", "fake: ask Q?")
    run(engine.wait_idle())
    engine.store.emit("assistant", {"text": CANARY}, task_id=t.id)
    done = finished_task(engine)
    plant(engine, done.id)
    engine.store.db.close()
    datacmd.prune(repo, retention(), now=time.time() + 365 * DAY)
    assert state(repo, t.id)["assistant"] and not state(repo, done.id)["assistant"]
    zero = {f"retention__{k}": 0 for k in datacmd.RETENTION_KEYS.values()}
    out = datacmd.prune(repo, retention(**zero), now=time.time() + 3650 * DAY)
    assert out == {"cutoffs": {}, "deleted": {}} and state(repo, done.id)["warning"]


def fake_backup(folder, name, created):
    d = folder / name
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({"reason": name.rsplit("-", 1)[-1], "created_at": created}))
    return d


def test_rotation_keeps_the_newest_ten_or_the_last_week_and_never_manual_backups(engine, repo):
    folder = backup_dir_for(repo / ".workgang" / "state.db")
    now = time.time()
    autos = [fake_backup(folder, f"2026{i:04d}-auto", now - i * DAY) for i in range(14)]   # one a day
    manual = fake_backup(folder, "20250101-manual", now - 400 * DAY)
    pre = fake_backup(folder, "20250101-pre-purge", now - 400 * DAY)
    assert datacmd.rotate_backups(repo, 10, 7, now) == 4
    assert all(b.exists() for b in autos[:10]) and not any(b.exists() for b in autos[10:])
    assert manual.exists() and pre.exists()
    # the last week is kept even beyond `keep`
    assert datacmd.rotate_backups(repo, 2, 7, now) == 2 and all(b.exists() for b in autos[:8])


def test_engine_housekeeping_is_daily_backs_up_and_logs_retention(engine, repo):
    finished_task(engine)
    out = engine.housekeeping()
    assert out and out["backup"].endswith("-auto") and "transcripts" in out["cutoffs"]
    assert engine.housekeeping() is None                      # not again today
    again = engine.housekeeping(force=True)
    assert again is not None and "backup" not in again         # an automatic backup under a day old is enough
    recs = engine.store.db.execute("SELECT data FROM events WHERE type='retention'").fetchall()
    assert len(recs) == 2 and CANARY not in recs[0][0]
    assert len(datacmd.auto_backups(repo)) == 1


def test_backup_auto_off_and_the_prune_command(engine, repo, capsys):
    (repo / ".workgang" / "config.toml").write_text(
        (repo / ".workgang" / "config.toml").read_text() + '[backup]\nauto = "off"\n')
    from workgang.config import Config
    engine.config = Config.load(repo)
    out = engine.housekeeping()
    assert out is not None and "backup" not in out and datacmd.auto_backups(repo) == []
    engine.store.db.close()
    cli.main(["data", "prune", "--repo", str(repo)])
    assert "pruned:" in capsys.readouterr().out
    s = Store(repo / ".workgang" / "state.db")
    try:
        assert s.db.execute("SELECT COUNT(*) FROM events WHERE type='retention'").fetchone()[0] == 2
    finally:
        s.db.close()
