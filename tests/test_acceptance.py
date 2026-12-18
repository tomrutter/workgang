"""Structured acceptance checks in task specs (T14): parsing, validation, versions and every round trip."""
import json

import pytest
from conftest import run

from workgang import specs
from workgang.mcp_server import Project, Server
from workgang.models import (
    Kind,
    Status,
    Task,
    acceptance_warnings,
    check_version,
    normalise_acceptance,
)
from workgang.runner.base import Bridge

HAND_WRITTEN = """---
schema: 2
id: T{n}
title: Write the CSV exporter
kind: build
acceptance:
- {{id: tests, command: "  pytest -q tests/test_export.py  "}}
- id: columns
  kind: human
  description: The columns match the finance sign-off
- id: style
  kind: review
  description: Reads like the rest of src/export
- id: lint
  kind: command
  command: ruff check src/export
  required: false
  description: No new lint
---

Add `export_csv(items)`.
"""

CANONICAL = [
    {"id": "tests", "description": "", "kind": "command", "command": "pytest -q tests/test_export.py",
     "required": True},
    {"id": "columns", "description": "The columns match the finance sign-off", "kind": "human", "command": "",
     "required": True},
    {"id": "style", "description": "Reads like the rest of src/export", "kind": "review", "command": "",
     "required": False},
    {"id": "lint", "description": "No new lint", "kind": "command", "command": "ruff check src/export",
     "required": False},
]


def a_plan(engine):
    g = engine.create_goal("G", "", auto_plan=False)
    return engine.create_plan(g.id, "P", "", with_planner=False)


# ==== parsing and validation ===================================================================
def test_normalise_fills_defaults_and_canonical_form():
    raw = [{"id": "tests", "command": "  pytest -q tests/test_export.py  "},
           {"id": "columns", "kind": "human", "description": "The columns match the finance sign-off"},
           {"id": "style", "kind": "review", "description": "Reads like the rest of src/export"},
           {"id": "lint", "kind": "command", "command": "ruff check src/export", "required": False,
            "description": "No new lint"}]
    assert normalise_acceptance(raw) == CANONICAL
    assert normalise_acceptance(None) == normalise_acceptance([]) == normalise_acceptance("") == []
    assert normalise_acceptance(CANONICAL) == CANONICAL   # idempotent


@pytest.mark.parametrize("checks, message", [
    ("pytest -q", "acceptance must be a list"),
    (["pytest -q"], r"acceptance\[0\]: a check is a mapping"),
    ([{"kind": "command", "command": "x"}], r"acceptance\[0\]: id must be"),
    ([{"id": "has space", "kind": "command", "command": "x"}], "id must be"),
    ([{"id": "t", "kind": "shell", "command": "x"}], r"acceptance\[0\] \(id 't'\): kind must be one of command, "
                                                      "human, review, not 'shell'"),
    ([{"id": "t", "kind": "command"}], "a command check needs a non-empty command"),
    ([{"id": "t", "kind": "command", "command": ["pytest", "-q"]}], "command must be a single shell command"),
    ([{"id": "h", "kind": "human"}], "a human check needs a description"),
    ([{"id": "h", "kind": "human", "description": "d", "command": "x"}], "only command checks have a command"),
    ([{"id": "r", "kind": "review", "description": "d", "required": True}], "review checks are advisory"),
    ([{"id": "t", "kind": "command", "command": "x", "required": "yes please"}], "required must be true or false"),
    ([{"id": "t", "kind": "command", "command": "x", "requird": False}], "unknown key"),
    ([{"id": "t", "command": "x"}, {"id": "u", "command": "y"}, {"id": "t", "command": "z"}],
     r"acceptance\[2\] \(id 't'\): duplicate id"),
])
def test_invalid_checks_are_rejected_with_a_clear_message(checks, message):
    with pytest.raises(ValueError, match=message):
        normalise_acceptance(checks)


def test_version_ignores_description_and_formatting_only():
    base = {"id": "tests", "kind": "command", "command": "pytest -q", "required": True}
    v = check_version(base)
    assert len(v) == 64 and v == check_version({**base, "description": "reworded"})
    assert v == check_version({"id": "tests", "command": "  pytest -q\n"})   # defaults and whitespace
    assert v != check_version({**base, "command": "pytest -q -x"})
    assert v != check_version({**base, "required": False})
    assert v != check_version({**base, "id": "unit"})
    assert specs.check_version is check_version   # specs re-exports the helper for the gate (T15)


def test_build_tasks_without_a_command_check_warn_but_are_accepted():
    assert acceptance_warnings(Kind.BUILD, [])
    assert acceptance_warnings("build", CANONICAL[1:3])   # human and review only
    assert acceptance_warnings(Kind.BUILD, CANONICAL) == []
    assert acceptance_warnings(Kind.REVIEW, []) == []
    t = Task(id="T1", plan_id="P1", title="t", kind=Kind.BUILD)
    assert t.to_dict()["acceptance_warnings"] and t.to_dict()["acceptance"] == []
    t.status = Status.DONE
    assert t.to_dict()["acceptance_warnings"] == []      # finished work isn't nagged about


# ==== files and the database ===================================================================
def test_file_to_db_to_file_is_lossless(engine):
    p = a_plan(engine)
    tid = engine.store.next_id("T")
    n = int(tid[1:])
    path = specs.task_path(engine.repo, p.id, tid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(HAND_WRITTEN.format(n=n), encoding="utf-8")

    engine.sync_from_files()
    t = engine.store.task(tid)
    assert t.acceptance == CANONICAL
    assert t.to_dict()["acceptance_warnings"] == []

    specs.write_task(engine.repo, t)          # DB -> file
    written = path.read_text(encoding="utf-8")
    meta, _ = specs.parse(written)
    assert meta["schema"] == specs.SCHEMA_VERSION
    assert meta["acceptance"][0] == {"id": "tests", "kind": "command", "command": "pytest -q tests/test_export.py",
                                     "required": True}
    assert list(meta["acceptance"][3]) == ["id", "description", "kind", "command", "required"]
    (loaded,) = [x for x in specs.load_all(engine.repo)[2] if x.id == tid]
    assert loaded.acceptance == CANONICAL
    assert [check_version(c) for c in loaded.acceptance] == [check_version(c) for c in CANONICAL]

    # the canonical file survives file -> DB -> file byte for byte
    engine.sync_from_files()
    specs.write_task(engine.repo, engine.store.task(tid))
    assert path.read_text(encoding="utf-8") == written

    # a hand edit to the checks reaches the database on the next sync
    path.write_text(written.replace("ruff check src/export", "ruff check ."), encoding="utf-8")
    engine.sync_from_files()
    assert engine.store.task(tid).acceptance[3]["command"] == "ruff check ."


def test_tasks_without_checks_write_no_acceptance_key(engine):
    p = a_plan(engine)
    t = engine.create_task(p.id, "Plain", "external", "Waiting.")
    meta, _ = specs.parse(specs.task_path(engine.repo, p.id, t.id).read_text(encoding="utf-8"))
    assert "acceptance" not in meta and engine.store.task(t.id).acceptance == []


def test_invalid_checks_in_a_file_are_refused_naming_file_and_check(engine):
    p = a_plan(engine)
    path = specs.task_path(engine.repo, p.id, "T90")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\nschema: 2\nid: T90\ntitle: x\nkind: build\nacceptance:\n- id: t\n  kind: shell\n---\n\nb\n",
                    encoding="utf-8")
    with pytest.raises(ValueError, match=r"tasks/T90.md: acceptance\[0\] \(id 't'\): kind must be one of"):
        specs.load_all(engine.repo)


# ==== the engine, the HTTP API and MCP =========================================================
def test_create_and_edit_task_validate_and_write_checks(engine):
    p = a_plan(engine)
    t = engine.create_task(p.id, "Build", "build", "b",
                           acceptance=[{"id": "tests", "kind": "command", "command": "pytest -q"}])
    assert engine.store.task(t.id).acceptance == [{"id": "tests", "description": "", "kind": "command",
                                                  "command": "pytest -q", "required": True}]
    with pytest.raises(ValueError, match="duplicate id"):
        engine.edit_task(t.id, acceptance=[{"id": "a", "command": "x"}, {"id": "a", "command": "y"}])
    assert engine.store.task(t.id).acceptance[0]["id"] == "tests"     # unchanged
    engine.edit_task(t.id, acceptance=[])
    meta, _ = specs.parse(specs.task_path(engine.repo, p.id, t.id).read_text(encoding="utf-8"))
    assert "acceptance" not in meta
    with pytest.raises(ValueError, match="kind must be one of"):
        engine.create_task(p.id, "Bad", "build", acceptance=[{"id": "t", "kind": "lint"}])


def test_http_api_round_trips_checks(engine):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient

    from workgang.server import create_app
    p = a_plan(engine)
    with TestClient(create_app(engine, start_engine=False), base_url="http://127.0.0.1:8765") as c:
        r = c.post("/api/tasks", json={"plan_id": p.id, "title": "Build", "kind": "build",
                                       "acceptance": CANONICAL[1:2]})
        assert r.status_code == 201, r.text
        t = r.json()
        assert t["acceptance"] == CANONICAL[1:2]
        assert t["acceptance_warnings"], "a build task with no command check is warned about"
        r = c.patch(f"/api/tasks/{t['id']}", json={"acceptance": CANONICAL})
        assert r.status_code == 200 and r.json()["acceptance"] == CANONICAL and r.json()["acceptance_warnings"] == []
        assert c.get(f"/api/tasks/{t['id']}").json()["task"]["acceptance"] == CANONICAL
        bad = c.patch(f"/api/tasks/{t['id']}", json={"acceptance": [{"id": "r", "kind": "review",
                                                                     "description": "d", "required": True}]})
        assert bad.status_code == 400 and "review checks are advisory" in bad.text
        bad = c.post("/api/tasks", json={"plan_id": p.id, "title": "x", "acceptance": [{"id": "t"}]})
        assert bad.status_code == 400 and "kind must be one of" in bad.text
    (loaded,) = [x for x in specs.load_all(engine.repo)[2] if x.id == t["id"]]
    assert loaded.acceptance == CANONICAL


def test_mcp_create_and_edit_pass_checks_through(engine):
    project = Project(engine.repo)
    p = a_plan(engine)

    def call(name, **args):
        res = Server(project).call_tool(name, args)
        return res["isError"], res["content"][0]["text"]

    err, text = call("create_task", plan_id=p.id, title="Build", acceptance=[{"id": "t", "command": "pytest -q"}])
    assert not err, text
    tid = json.loads(text)["id"]
    err, text = call("edit_task", task_id=tid, acceptance=CANONICAL)
    assert not err, text
    err, text = call("edit_task", task_id=tid, acceptance=[{"id": "t", "kind": "command"}])
    assert err and "non-empty command" in text
    (loaded,) = [x for x in specs.load_all(engine.repo)[2] if x.id == tid]
    assert loaded.acceptance == CANONICAL


def test_planner_proposals_carry_checks(engine):
    p = a_plan(engine)
    proposal = [{"key": "a", "title": "Build", "kind": "build",
                 "acceptance": [{"id": "tests", "kind": "command", "command": "pytest -q"}]},
                {"key": "b", "title": "Docs", "kind": "build", "depends_on": ["a"]}]
    planner = engine.create_task(p.id, "Plan", "plan", f"fake: propose {json.dumps(proposal)}\n"
                                                       "fake: review .workgang/reviews/plan.md")

    async def go():
        await engine.wait_idle()
        drafts = {t.title: t for t in engine.store.tasks() if t.status == Status.DRAFT}
        assert drafts["Build"].acceptance[0]["command"] == "pytest -q" and drafts["Docs"].acceptance == []
        (item,) = engine.store.inbox()   # unscoped, and Docs has no criteria: plan lint errors (T21)
        await engine.respond(item.id, {"verdict": "approve", "override": True})

    run(go())
    built = next(t for t in engine.store.tasks() if t.title == "Build")
    meta, _ = specs.parse(specs.task_path(engine.repo, p.id, built.id).read_text(encoding="utf-8"))
    assert meta["acceptance"] == [{"id": "tests", "kind": "command", "command": "pytest -q", "required": True}]
    assert planner.id


def test_proposal_tool_rejects_bad_checks_and_warns_about_missing_ones(engine):
    p = a_plan(engine)
    planner = engine.create_task(p.id, "Plan", "plan", "")
    bridge = Bridge(validate_proposal=engine._validator(engine.store.task(planner.id)))
    bad = bridge.propose_tasks([{"key": "a", "title": "x", "kind": "build", "acceptance": [{"id": "t"}]}])
    assert bad.startswith("Proposal rejected: task 'a': acceptance[0] (id 't'): kind must be one of")
    ok = bridge.propose_tasks([{"key": "a", "title": "x", "kind": "build"},
                               {"key": "b", "title": "y", "kind": "build",
                                "acceptance": [{"id": "t", "kind": "command", "command": "pytest"}]}])
    assert "draft tasks recorded" in ok and "build task(s) a have no command acceptance check" in ok


# ---- waivers and human checks over the API and MCP (T16) ---------------------------------------------
def test_http_waive_needs_a_reason_and_records_who(engine):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient

    from workgang.server import create_app
    p = a_plan(engine)
    t = engine.create_task(p.id, "Build", "build", acceptance=CANONICAL)
    with TestClient(create_app(engine, start_engine=False), base_url="http://127.0.0.1:8765") as c:
        url = f"/api/tasks/{t.id}/checks/columns/waive"
        r = c.post(url, json={"reason": " "})
        assert r.status_code == 400 and "needs a reason" in r.text
        assert c.post(f"/api/tasks/{t.id}/checks/nope/waive", json={"reason": "x"}).status_code == 400
        assert c.post("/api/tasks/T999/checks/columns/waive", json={"reason": "x"}).status_code == 404
        r = c.post(f"/api/tasks/{t.id}/checks/{CANONICAL[2]['id']}/waive", json={"reason": "x"})
        assert r.status_code == 400 and "advisory" in r.text          # review checks are never waived
        r = c.post(url, json={"reason": "finance signed off by email", "by": "Tom"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["waiver"]["status"] == "waived" and "Tom" in body["waiver"]["output"]
        assert {s["id"]: s["state"] for s in body["acceptance"]}["columns"] == "waived"
        assert c.post(url, json={"reason": "again"}).status_code == 400   # once per check version
    assert "finance signed off by email" in (engine.repo / ".workgang/context/decisions.md").read_text()


def test_an_agent_cannot_answer_a_human_check_or_waive_through_mcp(engine):
    p = a_plan(engine)
    t = engine.create_task(p.id, "Build", "build", "fake: write src/x.txt x\nfake: commit x",
                           acceptance=[{"id": "looks", "kind": "human", "description": "Looks right"}])
    run(engine.wait_idle())
    (item,) = engine.store.inbox(task_id=t.id)
    assert item.type == "check"
    from test_mcp_server import InProcessHttp
    for server in (Server(Project(engine.repo)), Server(Project(engine.repo, http=InProcessHttp(engine)))):
        for response in ({"verdict": "pass"}, {"verdict": "waive", "reason": "fine"},
                         {"action": "waive", "reason": "x"}):
            res = server.call_tool("respond", {"item_id": item.id, "response": response})
            assert res["isError"] and "person" in res["content"][0]["text"]
    assert engine.store.inbox_item(item.id).open and engine.store.task(t.id).status == Status.MERGING
    assert not [r for r in engine.store.evidence(t.id) if r["kind"] == "human" or r["status"] == "waived"]
