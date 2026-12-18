"""Versioned .workgang/ formats: `workgang upgrade`, its safety net, and the start-up check."""
import shutil
import sqlite3
from pathlib import Path

import pytest
from conftest import git

from workgang import specs, upgrade
from workgang.cli import main
from workgang.config import DEFAULT_TOML, Config
from workgang.engine import Engine
from workgang.models import Goal, Kind, Plan, Task
from workgang.runner.fake import FakeRunner
from workgang.store import DB_VERSION, Store
from workgang.upgrade import Migration, UpgradeError

FIXTURES = Path(__file__).parent / "fixtures" / "schemas"
# Every prior schema Workgang still reads, as a project written by the release that used it.
PRIOR = {"0.1.0": 0, "0.2.0": 1}


def snapshot(fdir: Path) -> dict[str, bytes]:
    return {f.relative_to(fdir).as_posix(): f.read_bytes() for f in sorted(fdir.rglob("*")) if f.is_file()}


def make_project(repo: Path, release: str, with_db: bool = True) -> Path:
    shutil.copytree(FIXTURES / release / ".workgang", repo / ".workgang")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", f"a project from Workgang {release}")
    if with_db:
        store = Store(repo / ".workgang" / "state.db")
        store.upsert_goal(Goal("G1", "Ship CSV export", ""))
        store.set_setting("mode", "attended")
        store.db.close()
    return repo / ".workgang"


def test_registry_leads_to_the_current_schema():
    assert upgrade.check_registry(upgrade.MIGRATIONS) == specs.SCHEMA_VERSION
    assert tomllib_schema(DEFAULT_TOML) == specs.SCHEMA_VERSION
    with pytest.raises(ValueError):
        upgrade.check_registry([Migration(1, "gap", lambda k, t: t)])


def tomllib_schema(text: str) -> int:
    import tomllib
    return tomllib.loads(text)["schema"]


@pytest.mark.parametrize("release", sorted(PRIOR))
def test_upgrades_every_prior_schema_and_the_result_loads(repo, release):
    fdir = make_project(repo, release)
    before_goals, before_plans, before_tasks = specs.load_all(repo)
    assert upgrade.startup_check(repo), "an old project warns"

    report = upgrade.upgrade(repo)

    assert {c.rel for c in report.changes} == {
        ".workgang/config.toml", ".workgang/goals/G1.md", ".workgang/plans/P1/plan.md",
        ".workgang/plans/P1/tasks/T1.md", ".workgang/plans/P1/tasks/T2.md", ".workgang/plans/P1/tasks/T3.md"}
    assert all(c.from_schema == PRIOR[release] for c in report.changes)
    assert report.committed and report.backup is not None and report.backup.is_dir()
    # everything is at the current schema and loads to the same specs
    for path, kind in upgrade.spec_files(repo):
        assert upgrade.read_schema(kind, path.read_text(encoding="utf-8")) == specs.SCHEMA_VERSION
    assert specs.load_all(repo) == (before_goals, before_plans, before_tasks)
    cfg = Config.load(repo)
    assert cfg.get("git.main_branch") == "main" and cfg.get("gate.commands") == ["pytest -q"]
    assert upgrade.db_version(repo) == DB_VERSION
    assert upgrade.startup_check(repo) == []
    # only the schema line was added: the rest of each file is untouched
    now = specs.SCHEMA_VERSION
    t2 = (fdir / "plans/P1/tasks/T2.md").read_text(encoding="utf-8")
    original = (FIXTURES / release / ".workgang/plans/P1/tasks/T2.md").read_text()
    assert t2 == original.replace("---\nschema: 1\n", "---\n", 1).replace("---\n", f"---\nschema: {now}\n", 1)
    config = (fdir / "config.toml").read_text(encoding="utf-8")
    assert config.startswith("# Workgang configuration.")
    if PRIOR[release] == 0:
        assert f"\nschema = {now}\n\n[git]\n" in config
    else:
        assert f"\nschema = {now}               # .workgang/" in config
    # one commit on main, with exactly the upgraded files; the tree is clean
    assert f"upgrade .workgang/ files to schema {now}" in git(repo, "log", "-1", "--format=%s")
    assert len(git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()) == 6
    assert git(repo, "status", "--porcelain", "-uno") == ""
    # the database still opens and kept its data; an engine starts on the result
    e = Engine(repo, runner=FakeRunner())
    e.sync_from_files()
    assert [g.id for g in e.store.goals()] == ["G1"] and len(e.store.tasks()) == 3
    assert e.store.get_setting("mode") == "attended"
    e.store.db.close()
    # a second run has nothing to do
    assert not upgrade.upgrade(repo).needed


def test_dry_run_changes_nothing_on_disk(repo, capsys):
    fdir = make_project(repo, "0.1.0")
    before = snapshot(fdir)
    head = git(repo, "rev-parse", "HEAD")
    main(["upgrade", "--dry-run", "--repo", str(repo)])
    out = capsys.readouterr().out
    now = specs.SCHEMA_VERSION
    assert f".workgang/plans/P1/tasks/T2.md  (schema 0 -> {now})" in out
    assert f"+schema: {now}" in out and f"+schema = {now}" in out
    assert "Dry run: nothing was written" in out
    assert snapshot(fdir) == before
    assert git(repo, "rev-parse", "HEAD") == head
    assert not (repo / ".git" / "workgang-backups").exists()


def test_failing_file_migration_writes_nothing(repo):
    fdir = make_project(repo, "0.1.0")
    before = snapshot(fdir)

    def boom(kind, text):
        raise RuntimeError("bad migration")
    with pytest.raises(UpgradeError, match="nothing was written"):
        upgrade.upgrade(repo, migrations=[Migration(0, "explodes", boom)])
    assert snapshot(fdir) == before


def test_migration_that_raises_midway_restores_files_and_database(repo):
    fdir = make_project(repo, "0.1.0")
    before = snapshot(fdir)
    head = git(repo, "rev-parse", "HEAD")

    def rewrite(kind, text):
        return text.replace("CSV", "TSV")

    def db_then_boom(con: sqlite3.Connection):
        con.execute("DELETE FROM goals")
        con.commit()   # really lands in the file before the failure
        raise RuntimeError("database step failed")

    with pytest.raises(UpgradeError, match="restored"):
        upgrade.upgrade(repo, migrations=[Migration(0, "rewrites, then fails", rewrite, db_then_boom)])
    assert snapshot(fdir) == before, "files and state.db are byte-identical"
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "status", "--porcelain", "-uno") == ""


def test_result_that_does_not_load_is_rolled_back(repo):
    fdir = make_project(repo, "0.1.0")
    before = snapshot(fdir)

    def break_yaml(kind, text):
        return text.replace("title:", "title: [unclosed", 1) if kind == "task" else text
    with pytest.raises(UpgradeError, match="restored"):
        upgrade.upgrade(repo, migrations=[Migration(0, "breaks YAML", break_yaml)])
    assert snapshot(fdir) == before


def test_refuses_off_main_and_dirty_files(repo):
    fdir = make_project(repo, "0.1.0")
    (fdir / "goals/G1.md").write_text("---\nid: G1\ntitle: Edited\n---\n", encoding="utf-8")
    before = snapshot(fdir)
    with pytest.raises(UpgradeError, match="uncommitted"):
        upgrade.upgrade(repo)
    git(repo, "checkout", "-q", "--", ".workgang")
    git(repo, "checkout", "-q", "-b", "other")
    with pytest.raises(UpgradeError, match="not main"):
        upgrade.upgrade(repo)
    assert snapshot(fdir)["goals/G1.md"] != before["goals/G1.md"]   # the checkout, not the upgrader


def test_newer_files_are_refused(repo, capsys):
    fdir = make_project(repo, "0.1.0", with_db=False)
    t = fdir / "plans/P1/tasks/T2.md"
    t.write_text(upgrade.set_schema("task", t.read_text(encoding="utf-8"), specs.SCHEMA_VERSION + 1),
                 encoding="utf-8")
    with pytest.raises(specs.SchemaError, match="understands schema"):
        upgrade.startup_check(repo)
    with pytest.raises(specs.SchemaError):
        specs.load_all(repo)
    with pytest.raises(UpgradeError, match="Upgrade Workgang"):
        upgrade.upgrade(repo)
    with pytest.raises(SystemExit) as exc:
        main(["status", "--repo", str(repo)])
    assert f"understands schema {specs.SCHEMA_VERSION} at most" in str(exc.value)


def test_newer_database_is_refused(repo):
    make_project(repo, "0.1.0")
    con = sqlite3.connect(repo / ".workgang" / "state.db")
    con.execute(f"PRAGMA user_version = {DB_VERSION + 1}")
    con.close()
    with pytest.raises(specs.SchemaError, match="state.db"):
        upgrade.startup_check(repo)


def test_older_files_print_a_warning_naming_upgrade(repo, capsys):
    make_project(repo, "0.1.0", with_db=False)
    main(["status", "--repo", str(repo)])
    err = capsys.readouterr().err
    assert "warning:" in err and "workgang upgrade" in err and "schema 0" in err


def test_written_files_record_the_schema(engine):
    g = engine.create_goal("A goal", "", auto_plan=False)
    p = engine.create_plan(g.id, "A plan", "", with_planner=False)
    t = engine.create_task(p.id, "A task", "build", "fake: done")
    repo = engine.repo
    for path in (specs.goal_path(repo, g.id), specs.plan_path(repo, p.id), specs.task_path(repo, p.id, t.id)):
        meta, _ = specs.parse(path.read_text(encoding="utf-8"))
        assert meta["schema"] == specs.SCHEMA_VERSION


def test_new_project_starts_without_warnings(repo, tmp_path):
    e = Engine(repo, runner=FakeRunner())
    e.init_project()
    e.store.db.close()
    assert upgrade.startup_check(repo) == []
    assert Config.load(repo).get("schema") == specs.SCHEMA_VERSION


def test_set_schema_keeps_everything_else():
    md = "---\r\nid: T1\r\ntitle: x\r\n---\r\nbody\r\n"
    assert upgrade.set_schema("task", md, 1) == "---\r\nschema: 1\r\nid: T1\r\ntitle: x\r\n---\r\nbody\r\n"
    assert upgrade.set_schema("task", "---\nschema: 0\nid: T1\n---\nb\n", 2) == "---\nschema: 2\nid: T1\n---\nb\n"
    bare = upgrade.set_schema("task", "Just a body\n", 1)
    assert specs.parse(bare) == ({"schema": 1}, "\nJust a body\n")
    toml = 'schema = 1  # keep me\n[git]\nmain_branch = "main"\n'
    assert upgrade.set_schema("config", toml, 2) == 'schema = 2  # keep me\n[git]\nmain_branch = "main"\n'
    assert upgrade.set_schema("config", '[git]\nx = 1\n', 1) == 'schema = 1\n\n[git]\nx = 1\n'
    assert upgrade.set_schema("config", '', 1) == 'schema = 1\n'
    # a key called schema inside a table is not the file's schema
    assert upgrade.read_schema("config", '[agents.x]\nschema = 5\n') == 0


def test_spec_round_trip_with_schema():
    t = Task(id="T1", plan_id="P1", title="t", kind=Kind.BUILD, body="b")
    meta, _ = specs.parse(specs.render({"schema": 1, "id": t.id}, t.body))
    assert specs.schema_of(meta) == 1
    assert specs.schema_of({}) == 0
    with pytest.raises(specs.SchemaError):
        specs.schema_of({"schema": "one"})
    assert Plan("P1", "G1", "p").scope == []
