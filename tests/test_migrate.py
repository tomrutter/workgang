"""`workgang migrate`: detecting existing plan/task formats and importing them additively."""
import json
import os
from pathlib import Path

import pytest
from conftest import git, run

from workgang import migrate
from workgang.cli import main
from workgang.config import Config
from workgang.models import Kind, Status


def write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def by_format(inv, fmt):
    return next(s for s in inv.sources if s.format == fmt)


def titles(source):
    return [t.title for t in source.open_tasks]


# ---- detectors -------------------------------------------------------------------------------------
def test_task_master_tagged(tmp_path):
    write(tmp_path, ".taskmaster/tasks/tasks.json", json.dumps({
        "master": {"tasks": [
            {"id": 1, "title": "Set up repo", "status": "done", "dependencies": []},
            {"id": 2, "title": "Build API", "status": "pending", "dependencies": [1], "priority": "high",
             "details": "Use FastAPI", "testStrategy": "pytest",
             "subtasks": [{"id": 1, "title": "Routes", "status": "done"}, {"id": 2, "title": "Auth"}]},
            {"id": 3, "title": "Docs", "status": "pending", "dependencies": [2, "2.1"]}]},
        "feature-x": {"tasks": [{"id": 1, "title": "Spike", "status": "pending"}]}}))
    s = by_format(migrate.inventory(tmp_path), "task-master")
    assert [p.title for p in s.plans] == ["Task Master: master", "Task Master: feature-x"]
    api = s.plans[0].tasks[1]
    assert api.priority == 2 and api.depends_on == ["task-master:master:1"]
    assert "Use FastAPI" in api.body and "- [x] Routes" in api.body and "- [ ] Auth" in api.body
    assert s.plans[0].tasks[2].depends_on == ["task-master:master:2", "task-master:master:2"]
    assert len(s.done_tasks) == 1 and len(s.open_tasks) == 3


def test_task_master_legacy(tmp_path):
    write(tmp_path, "tasks/tasks.json", json.dumps({"tasks": [{"id": 1, "title": "Only", "status": "pending"}]}))
    s = by_format(migrate.inventory(tmp_path), "task-master")
    assert s.plans[0].title == "Task Master tasks" and titles(s) == ["Only"]


def test_backlog_md(tmp_path):
    write(tmp_path, "backlog/tasks/task-1 - Login.md",
          "---\nid: task-1\ntitle: Login\nstatus: Done\n---\n\n## Description\n\nLog in.\n")
    write(tmp_path, "backlog/tasks/task-2 - Logout.md",
          "---\nid: task-2\ntitle: Logout\nstatus: To Do\npriority: high\ndependencies: [task-1]\nlabels: [auth]\n"
          "---\n\n## Description\n\n<!-- SECTION:DESCRIPTION:BEGIN -->\nLog out.\n<!-- SECTION:DESCRIPTION:END -->\n")
    write(tmp_path, "backlog/drafts/draft-1 - Idea.md", "---\nid: draft-1\ntitle: Idea\n---\n")
    s = by_format(migrate.inventory(tmp_path), "backlog-md")
    t = s.open_tasks[0]
    assert t.title == "Logout" and t.depends_on == ["backlog-md:task-1"] and t.priority == 2
    assert "Log out." in t.body and "SECTION" not in t.body and "Labels: auth" in t.body
    assert "draft" in s.note


def test_spec_kit_phases(tmp_path):
    write(tmp_path, "specs/001-photo-albums/spec.md", "# Spec\n")
    write(tmp_path, "specs/001-photo-albums/tasks.md", """# Tasks: Photo albums

## Phase 1: Setup (Shared Infrastructure)
- [x] T001 Create project structure
- [ ] T002 [P] Configure linting

## Phase 2: Foundational (Blocking Prerequisites)
- [ ] T003 Database schema

## Phase 3: User Story 1 - Create albums (Priority: P1)
- [ ] T004 [P] [US1] Album model in src/models/album.py

## Phase 4: User Story 2 - Share albums (Priority: P2)
- [ ] T005 [US2] Share endpoint

## Phase 5: Polish & Cross-Cutting Concerns
- [ ] T006 Docs
""")
    s = by_format(migrate.inventory(tmp_path), "spec-kit")
    p = s.plans[0]
    assert p.title == "Spec: Photo albums" and "specs/001-photo-albums/spec.md" in p.body
    k = {t.title.split(" (")[0]: t for t in p.tasks}
    assert list(k) == ["Setup", "Foundational", "User Story 1 - Create albums", "User Story 2 - Share albums",
                       "Polish & Cross-Cutting Concerns"]
    setup, found, us1, us2, polish = p.tasks
    assert found.depends_on == [setup.key]
    assert us1.depends_on == [found.key] and us2.depends_on == [found.key]
    assert polish.depends_on == [us1.key, us2.key]
    assert "T004" in us1.body and not setup.done


def test_kiro_tasks(tmp_path):
    write(tmp_path, ".kiro/specs/auth/requirements.md", "# Req\n")
    write(tmp_path, ".kiro/specs/auth/tasks.md", """# Implementation Plan

- [x] 1. Set up models
  - Create User model
  - _Requirements: 1.1_
- [ ] 2. Login flow
  - [ ] 2.1 Form
  - [ ] 2.2 Session
  - _Requirements: 2.1_
- [ ] 3. Logout
""")
    s = by_format(migrate.inventory(tmp_path), "kiro")
    t1, t2, t3 = s.plans[0].tasks
    assert t1.done and not t2.done and t2.title == "Login flow" and "2.1 Form" in t2.body
    assert t2.depends_on == [t1.key] and t3.depends_on == [t2.key]


def test_superpowers_plan_and_prose(tmp_path):
    write(tmp_path, "docs/superpowers/plans/2026-01-02-search.md", """# Search Implementation Plan

> **For agentic workers:** use superpowers:executing-plans

**Goal:** Add full-text search.

---

### Task 1: Index

**Files:**
- Create: `src/index.py`

- [x] **Step 1: Write the failing test**
- [x] **Step 2: Implement**

### Task 2: Query API

- [ ] **Step 1: Write the failing test**
""")
    write(tmp_path, "docs/plans/old-notes.md", "# Some ideas\n\nWe should probably add caching.\n")
    inv = migrate.inventory(tmp_path)
    s = by_format(inv, "superpowers")
    p = s.plans[0]
    assert p.title == "Search" and "**Goal:** Add full-text search." in p.body
    assert [t.title for t in p.tasks] == ["Index", "Query API"]
    assert p.tasks[0].done and not p.tasks[1].done and p.tasks[1].depends_on == [p.tasks[0].key]
    assert by_format(inv, "superpowers-prose").paths == ["docs/plans/old-notes.md"]


def test_scratch_issues(tmp_path):
    write(tmp_path, ".scratch/checkout/spec.md", "# Checkout spec\n")
    write(tmp_path, ".scratch/checkout/issues/01-cart.md", "# Cart model\n\nStatus: resolved\n\nBuild the cart.\n")
    write(tmp_path, ".scratch/checkout/issues/02-pay.md",
          "# Payment\n\nStatus: ready-for-agent\nBlocked by: 01\n\nTake payment.\n\n## Comments\n\nStatus: nope\n")
    write(tmp_path, ".scratch/checkout/issues/03-copy.md", "# Copy review\n\nStatus: ready-for-human\nBlocked by: 01, 02\n")
    write(tmp_path, ".scratch/onboarding/spec.md", "# Onboarding\n\nIdeas only.\n")
    inv = migrate.inventory(tmp_path)
    s = by_format(inv, "scratch")
    cart, pay, copy = s.plans[0].tasks
    assert cart.done and not pay.done
    assert pay.depends_on == ["scratch:checkout:1"] and pay.kind == "build"
    assert copy.kind == "external" and copy.depends_on == ["scratch:checkout:1", "scratch:checkout:2"]
    assert ".scratch/checkout/spec.md" in s.plans[0].body
    assert by_format(inv, "scratch-specs").paths == [".scratch/onboarding/spec.md"]


def test_scratch_github_tracker_note(tmp_path):
    write(tmp_path, "docs/agents/issue-tracker.md", "Issues live in GitHub Issues for this repo.\n")
    write(tmp_path, ".scratch/x/notes.txt", "")
    s = by_format(migrate.inventory(tmp_path), "scratch-github")
    assert "--github-issues" in s.note and not s.importable


def test_ccpm_epics(tmp_path):
    write(tmp_path, ".claude/prds/notify.md", "# PRD\n")
    write(tmp_path, ".claude/prds/billing.md", "# Billing PRD\n")
    write(tmp_path, ".claude/epics/notify/epic.md", "---\nname: notify\nstatus: in-progress\n---\n\n# Epic\n")
    write(tmp_path, ".claude/epics/notify/001.md", "---\nname: Schema\nstatus: closed\n---\n\nDo it.\n")
    write(tmp_path, ".claude/epics/notify/002.md",
          "---\nname: Sender\nstatus: open\ndepends_on: [001]\nparallel: true\nconflicts_with: [003]\n---\n\nSend.\n")
    write(tmp_path, ".claude/epics/notify/002-analysis.md", "analysis")
    inv = migrate.inventory(tmp_path)
    s = by_format(inv, "ccpm")
    assert [t.title for t in s.plans[0].tasks] == ["Schema", "Sender"]
    sender = s.open_tasks[0]
    assert sender.depends_on == ["ccpm:notify:1"] and "Conflicts with: 3" in sender.body
    assert by_format(inv, "prose").paths == [".claude/prds/billing.md"]   # notify's PRD is covered by its epic


def test_bmad_stories(tmp_path):
    write(tmp_path, "docs/prd.md", "# PRD\n")
    write(tmp_path, "docs/stories/1.1.setup.md", "# Story 1.1: Project setup\n\n## Status\n\nDone\n")
    write(tmp_path, "docs/stories/1.2.login.md", "# Story 1.2: Login\n\n## Status\n\nApproved\n")
    s = by_format(migrate.inventory(tmp_path), "bmad")
    setup, login = s.plans[0].tasks
    assert setup.done and login.title == "Login" and login.depends_on == [setup.key]


def test_claude_plan_files(tmp_path):
    write(tmp_path, ".claude/plans/jwt.plan.md", "---\nname: JWT auth\ntodos:\n  - id: a\n    content: Issue tokens\n"
                                                  "    status: completed\n  - id: b\n    content: Verify tokens\n"
                                                  "    dependencies: [a]\n---\n\nPlan text.\n")
    write(tmp_path, ".claude/plans/refactor.md", "# Refactor\n\nMove things around.\n")
    inv = migrate.inventory(tmp_path)
    s = by_format(inv, "claude-plans")
    assert s.plans[0].title == "JWT auth" and titles(s) == ["Verify tokens"]
    assert by_format(inv, "claude-plans-prose").paths == [".claude/plans/refactor.md"]


def test_checklists(tmp_path):
    write(tmp_path, "TODO.md", """# TODO

- [ ] Loose item

## Backend
- [ ] Add caching
  needs redis
- [x] Fix bug
- [ ] Rate limiting
  - [ ] per user

## Done
- [ ] Old thing that was finished
""")
    s = by_format(migrate.inventory(tmp_path), "checklist")
    assert [p.title for p in s.plans] == ["To do", "Backend", "Done"]
    assert titles(s) == ["Loose item", "Add caching", "Rate limiting"]
    caching = s.plans[1].tasks[0]
    assert caching.body == "needs redis"
    assert "per user" in s.plans[1].tasks[2].body


def test_todo_sections_without_checkboxes(tmp_path):
    write(tmp_path, "TODO.md", "## Add a CLI\n\nWrite a click CLI.\n\n## Write docs\n\nREADME.\n")
    s = by_format(migrate.inventory(tmp_path), "checklist")
    assert titles(s) == ["Add a CLI", "Write docs"] and s.open_tasks[0].body == "Write a click CLI."


def test_prose_and_empty_repo(tmp_path):
    assert migrate.inventory(tmp_path).sources == []
    assert "No existing plans" in migrate.render(migrate.inventory(tmp_path))
    write(tmp_path, "ROADMAP.md", "# Roadmap\n\nQ1: search.\n")
    write(tmp_path, "docs/PLAN.md", "# Plan\n")
    s = by_format(migrate.inventory(tmp_path), "prose")
    assert s.fuzzy and s.paths == ["ROADMAP.md", "docs/PLAN.md"]


def test_github_issues_parsing(tmp_path):
    issues = [
        {"number": 4, "title": "Add search", "body": "Blocked by #3 and #9", "labels": [], "url": "u4"},
        {"number": 3, "title": "Index", "body": "", "labels": [{"name": "ready-for-agent"}], "url": "u3"},
        {"number": 5, "title": "Pick a font", "body": "", "labels": [{"name": "ready-for-human"}], "url": "u5"},
        {"number": 6, "title": "Nope", "body": "", "labels": [{"name": "wontfix"}], "url": "u6"},
    ]
    calls = []

    def fake_gh(args):
        calls.append(args)
        return json.dumps(issues)

    s = by_format(migrate.inventory(tmp_path, github=True, gh_run=fake_gh), "github")
    assert calls and calls[0][:2] == ["issue", "list"]
    t = {x.key: x for x in s.open_tasks}
    assert set(t) == {"github:3", "github:4", "github:5"}
    assert t["github:4"].depends_on == ["github:3"]          # #9 isn't an open issue
    assert t["github:5"].kind == "external" and "u4" in t["github:4"].body


def test_odd_files_do_not_crash(tmp_path):
    write(tmp_path, ".taskmaster/tasks/tasks.json", "{not json")
    write(tmp_path, "backlog/tasks/task-1.md", "---\n: : bad yaml [\n---\nbody\n")
    inv = migrate.inventory(tmp_path)
    assert "could not parse" in by_format(inv, "task-master").note
    assert by_format(inv, "backlog-md").open_tasks[0].title == "Task 1"


# ---- apply -----------------------------------------------------------------------------------------
def seed_repo(repo):
    write(repo, ".taskmaster/tasks/tasks.json", json.dumps({"master": {"tasks": [
        {"id": 1, "title": "Done already", "status": "done"},
        {"id": 2, "title": "Build API", "status": "pending", "dependencies": [1, 3]},
        {"id": 3, "title": "Schema", "status": "pending"},
        {"id": 4, "title": "Ghost dep", "status": "pending", "dependencies": [99]}]}}))
    write(repo, "ROADMAP.md", "# Roadmap\n\n- search\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "existing plans")


def test_apply_imports_additively_and_is_idempotent(engine, repo):
    seed_repo(repo)
    before = (repo / "ROADMAP.md").read_text()
    inv = migrate.inventory(repo)
    res = migrate.apply(engine, inv)
    assert res.goal and len(res.plans) == 2 and len(res.tasks) == 3 and len(res.planners) == 1
    tasks = {t.title: t for t in engine.store.tasks()}
    assert "Done already" not in tasks
    api, schema = tasks["Build API"], tasks["Schema"]
    assert api.depends_on == [schema.id]                       # done dep dropped, order resolved
    assert "could not be matched: task-master:master:99" in tasks["Ghost dep"].body
    planner = engine.store.task(res.planners[0])
    assert planner.kind == Kind.PLAN and "`ROADMAP.md`" in planner.body and api.id in planner.body
    plan = engine.store.plan(api.plan_id)
    assert "Done already" in plan.body and "workgang migrate" in plan.body
    # files written, committed, source untouched
    assert (repo / ".workgang" / "plans" / api.plan_id / "tasks" / f"{api.id}.md").exists()
    assert (repo / "ROADMAP.md").read_text() == before
    assert git(repo, "status", "--porcelain") == ""
    assert "migrate existing work" in git(repo, "log", "-1", "--format=%s")
    # a second run brings in only what is new
    again = migrate.inventory(repo)
    assert migrate.apply(engine, again).notes == ["nothing new to import"]
    tm = json.loads((repo / ".taskmaster/tasks/tasks.json").read_text())
    tm["master"]["tasks"].append({"id": 5, "title": "New work", "status": "pending", "dependencies": [3]})
    (repo / ".taskmaster/tasks/tasks.json").write_text(json.dumps(tm))
    res2 = migrate.apply(engine, migrate.inventory(repo))
    assert len(res2.tasks) == 1 and not res2.planners
    new = engine.store.task(res2.tasks[0])
    assert new.title == "New work" and new.depends_on == [schema.id]


def test_apply_under_existing_goal(engine, repo):
    seed_repo(repo)
    g = engine.create_goal("Existing", auto_plan=False)
    res = migrate.apply(engine, migrate.inventory(repo, only=["task-master"]), goal_id=g.id)
    assert res.goal == g.id and not res.planners
    assert all(engine.store.plan(p).goal_id == g.id for p in res.plans)


def test_migrated_tasks_run_and_planner_proposes(engine, repo):
    """End to end with the fake runner: imported tasks build in dependency order, and the migration
    planning task proposes drafts that become real tasks once approved."""
    write(repo, "TODO.md", "- [ ] First\n- [ ] Second\n")
    write(repo, "ROADMAP.md", "# Roadmap\n\nLater: search.\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "notes")
    res = migrate.apply(engine, migrate.inventory(repo))
    planner = engine.store.task(res.planners[0])
    proposal = [{"key": "search", "title": "Add search", "kind": "build", "depends_on": [res.tasks[0]],
                 "scope_reason": "touches the whole app", "description": "Acceptance criteria:\n- search works"}]
    engine.store.update_task(planner.id, body=planner.body + f"\nfake: propose {json.dumps(proposal)}\n"
                                                             "fake: review .workgang/reviews/plan.md")

    async def go():
        await engine.wait_idle()
    run(go())
    for tid in res.tasks:
        assert engine.store.task(tid).status == Status.DONE
    drafts = [t for t in engine.store.tasks() if t.status == Status.DRAFT]
    assert [t.title for t in drafts] == ["Add search"] and drafts[0].depends_on == [res.tasks[0]]
    item = next(i for i in engine.store.inbox() if i.task_id == planner.id)
    run(engine.respond(item.id, {"verdict": "approve"}))
    run(go())
    assert engine.store.task(drafts[0].id).status == Status.DONE


def test_cli_dry_run_and_apply(engine, repo, capsys):
    seed_repo(repo)
    main(["migrate", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert "Task Master" in out and "3 new task(s)" in out and "Dry run" in out
    assert not (repo / ".workgang" / "migrated.json").exists()
    main(["migrate", "--repo", str(repo), "--json"])
    data = json.loads(capsys.readouterr().out)
    assert {s["format"] for s in data["sources"]} == {"task-master", "prose"}
    main(["migrate", "--repo", str(repo), "--apply", "--only", "task-master"])
    assert "3 task(s)" in capsys.readouterr().out
    assert (repo / ".workgang" / "migrated.json").exists()


def test_cli_apply_refuses_while_serving(engine, repo, monkeypatch):
    seed_repo(repo)
    monkeypatch.setattr(migrate, "serving", lambda _repo: True)
    with pytest.raises(SystemExit) as exc:
        main(["migrate", "--repo", str(repo), "--apply"])
    assert "workgang serve" in str(exc.value)
    assert not (repo / ".workgang" / "migrated.json").exists()


# ---- without Claude ------------------------------------------------------------------------------
def test_agent_problem(monkeypatch):
    assert migrate.agent_problem(Config({"claude": {"runner": "fake"}})) is None
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert migrate.agent_problem(Config({"claude": {"runner": "claude", "auth": "api_key"}}))
    monkeypatch.setattr(migrate.importlib.util, "find_spec", lambda _name: object())
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert migrate.agent_problem(Config({"claude": {"runner": "claude", "auth": "api_key"}})) is None
    missing = Config({"agents": {"default": "other", "other": {"type": "cli", "command": ["no-such-agent-xyz"]}}})
    assert "no-such-agent-xyz" in migrate.agent_problem(missing)
    assert "no [agents.ghost]" in migrate.agent_problem(Config({"agents": {"default": "ghost"}}))
    assert migrate.prose_skip_reason(Config({"claude": {"runner": "fake"}})) == ""
    assert migrate.prose_skip_reason(Config({"claude": {"runner": "fake"}}), no_claude=True) == migrate.NO_CLAUDE
    assert "no agent session" in migrate.prose_skip_reason(missing)


def test_apply_without_claude_skips_prose_then_hands_it_off_later(engine, repo):
    seed_repo(repo)
    inv = migrate.inventory(repo)
    inv.skip_prose = migrate.NO_CLAUDE
    assert "1 file(s) skipped: --no-claude" in migrate.render(inv)
    res = migrate.apply(engine, inv)
    assert len(res.tasks) == 3 and len(res.plans) == 1 and not res.planners
    assert len(res.notes) == 1 and "`ROADMAP.md`" in res.notes[0] and "--no-claude" in res.notes[0]
    assert not any(t.kind == Kind.PLAN for t in engine.store.tasks())
    assert json.loads((repo / ".workgang" / "migrated.json").read_text())["prose"] == {}
    assert git(repo, "status", "--porcelain") == ""
    # still skipped: nothing to do, but say why
    again = migrate.inventory(repo)
    again.skip_prose = migrate.NO_CLAUDE
    notes = migrate.apply(engine, again).notes
    assert notes[0] == "nothing new to import" and "ROADMAP.md" in notes[1]
    # once an agent is available, the prose is handed off
    res2 = migrate.apply(engine, migrate.inventory(repo))
    assert not res2.tasks and len(res2.planners) == 1


def test_cli_no_claude(engine, repo, capsys):
    seed_repo(repo)
    main(["migrate", "--repo", str(repo), "--no-claude"])
    out = capsys.readouterr().out
    assert "3 new task(s)" in out and "skipped: --no-claude was given" in out
    main(["migrate", "--repo", str(repo), "--no-claude", "--json"])
    assert json.loads(capsys.readouterr().out)["skip_prose"] == migrate.NO_CLAUDE
    main(["migrate", "--repo", str(repo), "--apply", "--no-claude"])
    out = capsys.readouterr().out
    assert "3 task(s), 0 planning task(s)" in out and "Note: 1 prose file(s) not handed off" in out
    assert not any(t.kind == Kind.PLAN for t in engine.store.tasks())


def test_cli_skips_prose_when_no_agent_can_start(engine, repo, capsys, monkeypatch):
    """No --no-claude, but Claude isn't usable (here: no API key): structured work is still listed and prose
    is reported as skipped rather than queued for a session that would fail."""
    seed_repo(repo)
    cfg = repo / ".workgang" / "config.toml"
    cfg.write_text(cfg.read_text().replace('runner = "fake"', 'runner = "claude"\nauth = "api_key"'))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    main(["migrate", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert "3 new task(s)" in out and "skipped: no agent session can start" in out


def test_one_file_under_two_names_is_found_once(tmp_path):
    # On case-insensitive filesystems (macOS, Windows) TODO.md and todo.md are already one file; on a case-sensitive
    # one a hard link reproduces that.
    def alias(src: Path, dst: Path) -> None:
        if not dst.exists():
            os.link(src, dst)

    write(tmp_path, "TODO.md", "- [ ] Write docs\n")
    alias(tmp_path / "TODO.md", tmp_path / "todo.md")
    write(tmp_path, "docs/PLAN.md", "# Plan\n")
    alias(tmp_path / "docs" / "PLAN.md", tmp_path / "docs" / "plan.md")
    inv = migrate.inventory(tmp_path)
    assert [s.paths for s in inv.sources if s.format == "checklist"] == [["TODO.md"]]
    assert by_format(inv, "prose").paths == ["docs/PLAN.md"]
