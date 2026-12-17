"""Per-task write scopes for monorepos."""
import json

import pytest
from conftest import git, run

from workgang import scopes, specs
from workgang.config import Config
from workgang.models import InboxType, Status


def plan_of(engine, scope=None):
    g = engine.create_goal("Mono", auto_plan=False)
    return engine.create_plan(g.id, "Packages", with_planner=False, scope=scope)


# ---- matching -------------------------------------------------------------------------------

@pytest.mark.parametrize("path,pattern,ok", [
    ("packages/api/src/app.py", "packages/api/**", True),
    ("packages/api", "packages/api/**", False),
    ("packages/web/x.ts", "packages/api/**", False),
    ("packages/api/src/app.py", "packages/api", True),          # bare directory
    ("packages/api-old/x.py", "packages/api", False),
    ("docs/a.md", "docs/*.md", True),
    ("docs/sub/a.md", "docs/*.md", False),
    ("package.json", "**/package.json", True),
    ("packages/web/package.json", "**/package.json", True),
    ("packages\\api\\x.py", "packages/api/**", True),          # Windows separators
])
def test_matching(path, pattern, ok):
    assert scopes.matches(path, pattern) is ok


def test_normalise_and_overlap():
    assert scopes.normalise_patterns("packages/api/, ./docs/*.md") == ["packages/api/**", "docs/*.md"]
    with pytest.raises(ValueError):
        scopes.normalise_patterns(["../etc/**"])
    assert scopes.overlap(["packages/api/**"], ["packages/api/src/**"])
    assert not scopes.overlap(["packages/api/**"], ["packages/web/**"])
    assert scopes.overlap(["**/package.json"], ["packages/web/**"])     # leading wildcard: assume overlap
    assert not scopes.overlap([], ["packages/web/**"])                   # unscoped tasks aren't kept apart
    assert scopes.suggest("packages/api/src/x.py") == "packages/api/src/**"


# ---- storage --------------------------------------------------------------------------------

def test_scope_round_trips_through_spec_files(engine, repo):
    p = plan_of(engine, scope=["packages/**"])
    t = engine.create_task(p.id, "API", "build", scope=["packages/api/"])
    assert engine.store.task(t.id).scope == ["packages/api/**"]
    _, plans, tasks = specs.load_all(repo)
    assert plans[0].scope == ["packages/**"] and tasks[0].scope == ["packages/api/**"]
    path = specs.task_path(repo, p.id, t.id)
    path.write_text(path.read_text().replace("packages/api/**", "packages/web/**"))
    engine.sync_from_files()
    assert engine.store.task(t.id).scope == ["packages/web/**"]


def test_effective_scope_inherits_plan_default(engine):
    p = plan_of(engine, scope=["packages/api/**"])
    t = engine.create_task(p.id, "Inherit", "build")
    own = engine.create_task(p.id, "Own", "build", scope=["packages/web/**"])
    assert engine.effective_scope(engine.store.task(t.id)) == ["packages/api/**"]
    assert engine.effective_scope(engine.store.task(own.id)) == ["packages/web/**"]
    snap = {x["id"]: x for x in engine.snapshot()["tasks"]}
    assert snap[t.id]["scope_inherited"] and not snap[own.id]["scope_inherited"]


# ---- enforcement ----------------------------------------------------------------------------

def test_in_scope_task_merges(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "API", "build", "fake: edit packages/api/app.py ok\nfake: commit api",
                           scope=["packages/api/**"])
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE
    assert (repo / "packages/api/app.py").exists()


def test_edit_outside_scope_asks_and_widen_persists(engine, repo):
    p = plan_of(engine)
    t = engine.create_task(p.id, "API", "build", "fake: edit packages/shared/util.py x",
                           scope=["packages/api/**"])

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        assert item.type == InboxType.PERMISSION and item.payload["scope"]
        assert item.payload["path"] == "packages/shared/util.py"
        assert item.payload["suggest_scope"] == "packages/shared/**"
        await engine.respond(item.id, {"decision": "widen"})
        await engine.wait_idle()

    run(go())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE
    assert task.scope == ["packages/api/**", "packages/shared/**"]
    assert "packages/shared/**" in specs.task_path(repo, p.id, t.id).read_text()


def test_allow_once_grants_only_that_file(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "API", "build", "fake: edit packages/shared/one.py x",
                           scope=["packages/api/**"])

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        await engine.respond(item.id, {"decision": "once"})
        await engine.wait_idle()

    run(go())
    task = engine.store.task(t.id)
    assert task.status == Status.DONE and task.scope == ["packages/api/**"]


def test_gate_rejects_shell_writes_outside_scope_then_widen_merges(engine, repo):
    p = plan_of(engine)
    # 'write' simulates a shell command: it bypasses the Edit-tool check, so only the gate can catch it
    t = engine.create_task(p.id, "API", "build", "fake: write packages/web/oops.ts x\nfake: commit oops",
                           scope=["packages/api/**"])
    run(engine.wait_idle())
    task = engine.store.task(t.id)
    assert task.status == Status.ERROR and task.fix_attempts == 2
    (item,) = [i for i in engine.store.inbox() if i.type == InboxType.ERROR]
    assert item.payload["stage"] == "scope" and item.payload["files"] == ["packages/web/oops.ts"]
    assert not (repo / "packages/web/oops.ts").exists()

    async def widen():
        await engine.task_action(t.id, "widen", "packages/web/oops.ts")

    run(widen())
    assert engine.store.task(t.id).status == Status.DONE
    assert (repo / "packages/web/oops.ts").exists()


def test_review_docs_always_allowed(engine):
    p = plan_of(engine, scope=["packages/api/**"])
    t = engine.create_task(p.id, "Doc", "review", "fake: review .workgang/reviews/doc.md")

    async def go():
        await engine.wait_idle()
        (item,) = engine.store.inbox()
        await engine.respond(item.id, {"verdict": "approve"})

    run(go())
    assert engine.store.task(t.id).status == Status.DONE


def test_overlapping_scopes_do_not_run_together(engine):
    engine.set_max_parallel(3)
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build", "fake: sleep 0.3", scope=["packages/api/**"])
    b = engine.create_task(p.id, "B", "build", "fake: sleep 0.3", scope=["packages/api/src/**"])
    c = engine.create_task(p.id, "C", "build", "fake: sleep 0.3", scope=["packages/web/**"])

    async def go():
        started = await engine.tick()
        assert set(started) == {a.id, c.id}       # B waits: it overlaps A
        await engine.wait_idle()

    run(go())
    assert all(engine.store.task(x.id).status == Status.DONE for x in (a, b, c))


def test_scoped_gate_commands_run_for_touched_packages(engine, repo):
    cfg = repo / ".workgang/config.toml"
    cfg.write_text(cfg.read_text() + (
        '\n[[gate.scoped]]\nname = "api"\npaths = ["packages/api/**"]\ncommands = ["python -c \\"open(\'api-gate.txt\',\'w\')\\""]\n'
        '\n[[gate.scoped]]\nname = "web"\npaths = ["packages/web/**"]\ncommands = ["python -c \\"import sys; sys.exit(1)\\""]\n'))
    engine.config = Config.load(repo)
    engine.config.data["questions"]["live_wait_min_attended"] = 0
    p = plan_of(engine)
    t = engine.create_task(p.id, "API", "build", "fake: write packages/api/a.py x\nfake: commit a",
                           scope=["packages/api/**"])
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.DONE        # the failing web gate didn't run
    groups = [e["data"]["groups"] for e in engine.store.events(t.id) if e["type"] == "gate_groups"]
    assert groups == [["api"]]


def test_planner_proposals_carry_scopes_and_briefing_mentions_them(engine, repo):
    from workgang import context as ctxmod
    engine.create_goal("Mono app")
    planner = next(t for t in engine.store.tasks() if t.kind == "plan")
    proposal = [{"key": "a", "title": "API", "kind": "build", "scope": ["packages/api/"]}]
    engine.store.update_task(planner.id, body=f"fake: propose {json.dumps(proposal)}\n"
                                              f"fake: review .workgang/reviews/{planner.id}.md")
    run(engine.wait_idle())
    draft = next(t for t in engine.store.tasks() if t.title == "API")
    assert draft.scope == ["packages/api/**"]
    brief = ctxmod.build_prompt(repo, engine.store, draft, engine.config)
    assert "Your write scope" in brief and "`packages/api/**`" in brief
    assert git(repo, "status", "--porcelain") == ""
