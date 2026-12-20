"""The service layer shared by the HTTP API, the CLI and MCP (T52; design .workgang/reviews/T51.md)."""
import inspect
import json

import pytest

from conftest import run
from workgang import cli, service
from workgang.models import Status
from workgang.service import OPERATIONS, HttpClient, LocalClient, Service, ServiceError


def svc_call(engine, name, **args):
    return run(Service(engine, local=True).call(name, args))


def a_plan(engine, scope=None):
    g = engine.create_goal("G", "", auto_plan=False)
    return engine.create_plan(g.id, "P", "", with_planner=False, scope=scope)


# ==== the registry ==============================================================================
def test_registry_is_consistent():
    names = [o.name for o in OPERATIONS]
    assert len(names) == len(set(names))
    routes = [(o.method, o.path) for o in OPERATIONS]
    assert len(routes) == len(set(routes))
    for o in OPERATIONS:
        fn = getattr(Service, o.fn)
        assert inspect.iscoroutinefunction(fn), o.name
        params = inspect.signature(fn).parameters
        takes_any = any(p.kind == p.VAR_KEYWORD for p in params.values())
        for arg in [*o.props, *o.fixed]:
            assert takes_any or arg in params, (o.name, arg)
        assert set(o.path_params) <= set(o.required), o.name   # path parameters are always required
        assert o.method in ("GET", "POST", "PUT", "PATCH")
        assert (o.method == "GET") == o.read_only, o.name
        schema = o.schema()
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        json.dumps(schema)


def test_every_core_action_is_an_operation():
    """The core actions of review section 5.13, each reachable as one operation."""
    for name in ("goals.create", "plans.create", "plans.approve", "plans.reject", "tasks.create", "tasks.edit",
                 "tasks.cancel", "tasks.retry", "tasks.reopen", "tasks.restart", "tasks.reject", "tasks.resolve",
                 "tasks.widen", "tasks.message", "tasks.review", "inbox.respond", "project.pause",
                 "project.resume", "project.set_mode", "project.status", "tasks.list", "tasks.get", "inbox.list"):
        assert name in service.BY_NAME, name


# ==== validation and errors =====================================================================
def test_validation_refuses_unknown_missing_and_mistyped_fields(engine):
    p = a_plan(engine)
    with pytest.raises(ServiceError) as e:
        svc_call(engine, "tasks.create", plan_id=p.id, title="x", colour="red")
    assert e.value.code == "bad_request" and e.value.details["field"] == "colour" and e.value.status == 400
    with pytest.raises(ServiceError) as e:
        svc_call(engine, "tasks.create", plan_id=p.id)
    assert e.value.code == "bad_request" and e.value.details["field"] == "title"
    with pytest.raises(ServiceError) as e:
        svc_call(engine, "tasks.create", plan_id=p.id, title="x", priority="high")
    assert e.value.details["field"] == "priority"
    with pytest.raises(ServiceError) as e:
        svc_call(engine, "tasks.create", plan_id=p.id, title="x", kind="nope")
    assert "build" in e.value.details["allowed"]
    with pytest.raises(ServiceError) as e:
        svc_call(engine, "tasks.list", status=["ready", "sideways"])
    assert e.value.code == "bad_request"
    # the legacy aliases ignore unknown fields, as they always did
    t = run(Service(engine).call("tasks.create", {"plan_id": p.id, "title": "x", "colour": "red"}, strict=False))
    assert t["title"] == "x"
    # values from a query string or a command line are coerced by the schema
    o = service.op("tasks.events")
    assert o.coerce({"task_id": "T1", "after": "5", "limit": "10"}) == {"task_id": "T1", "after": 5, "limit": 10}
    assert service.op("tasks.list").coerce({"status": "ready,running"}) == {"status": ["ready", "running"]}
    assert service.op("inbox.list").coerce({"all": ""}) == {"all": True}
    with pytest.raises(ServiceError):
        o.coerce({"after": "soon"})


def test_engine_errors_become_codes(engine):
    p = a_plan(engine)
    t = engine.create_task(p.id, "Ext", "external", "")
    engine.refresh()
    cases = [
        (("tasks.get", {"task_id": "T99"}), "not_found", 404, 3),
        (("tasks.edit", {"task_id": t.id}), "bad_request", 400, 2),                    # nothing to change
        (("tasks.create", {"plan_id": "P99", "title": "x"}), "not_found", 404, 3),
        (("plans.create", {"goal_id": "G99", "title": "x"}), "not_found", 404, 3),
        (("tasks.create", {"plan_id": p.id, "title": "x", "depends_on": ["T99"]}), "bad_request", 400, 2),
        (("tasks.review", {"task_id": t.id, "verdict": "approve"}), "no_open_item", 409, 4),
        (("plans.approve", {"plan_id": p.id}), "no_open_item", 409, 4),
        (("inbox.respond", {"item_id": 9999, "response": {}}), "not_found", 404, 3),
        (("project.set_parallel", {"max_parallel": 0}), "bad_request", 400, 2),
        (("tasks.timeline", {"task_id": "T99"}), "not_found", 404, 3),
    ]
    for (name, args), code, status, exit_code in cases:
        with pytest.raises(ServiceError) as e:
            run(Service(engine, local=True).call(name, args))
        assert (e.value.code, e.value.status, e.value.exit_code) == (code, status, exit_code), (name, e.value)
        assert e.value.to_dict()["error"]["code"] == code
    (item,) = engine.store.inbox(task_id=t.id)
    svc_call(engine, "inbox.respond", item_id=item.id, response={"note": "here"})
    with pytest.raises(ServiceError) as e:
        svc_call(engine, "inbox.respond", item_id=item.id, response={"note": "again"})
    assert e.value.code == "conflict"


def test_reads_return_json_ready_shapes(engine):
    p = a_plan(engine)
    t = engine.create_task(p.id, "Ext", "external", "", deadline="2027-01-15")
    status = svc_call(engine, "project.status")
    assert status["api_version"] == 1 and status["tasks"][0]["id"] == t.id
    assert svc_call(engine, "project.ping")["repo"] == str(engine.repo)
    assert [x["id"] for x in svc_call(engine, "tasks.list", status=["waiting_external"])["items"]] == [t.id]
    assert svc_call(engine, "tasks.list", plan="P99")["items"] == []
    got = svc_call(engine, "tasks.get", task_id=t.id, events=2)
    assert got["task"]["deadline"] == "2027-01-15"
    assert len(got["events"]["items"]) <= 2 and got["merge_ops"] == [] and got["evidence"] == []
    evs = svc_call(engine, "tasks.events", task_id=t.id, limit=1)
    assert len(evs["items"]) == 1 and evs["next_after"] == evs["items"][0]["id"]
    rest = svc_call(engine, "tasks.events", task_id=t.id, after=evs["next_after"], limit=1000)
    assert rest["next_after"] is None and all(e["id"] > evs["next_after"] for e in rest["items"])
    (row,) = svc_call(engine, "inbox.list")["items"]
    assert row["task"]["id"] == t.id and "triage" in row and row["links"] == []
    assert svc_call(engine, "inbox.get", item_id=row["id"])["id"] == row["id"]
    settings = svc_call(engine, "settings.get")
    assert settings["mode"] == "attended" and "config" in settings
    assert set(svc_call(engine, "caps.get")["caps"]) == {"attended", "unattended"}
    for name in ("notes.list", "ledger.commits", "rollback.points", "events.recent", "grants.list"):
        assert isinstance(svc_call(engine, name)["items"], list), name
    json.dumps([status, got, settings], default=str)


def test_writes_and_the_review_and_plan_sugar(engine):
    p = a_plan(engine, scope=["src/**"])
    proposal = [{"key": "a", "title": "Build", "kind": "build", "scope": ["src/a/**"],
                 "acceptance": [{"id": "tests", "kind": "command", "command": "python -c pass"}]}]
    planner = engine.create_task(p.id, "Plan", "plan", f"fake: propose {json.dumps(proposal)}\n"
                                                       "fake: review .workgang/reviews/plan.md")
    run(engine.wait_idle())
    assert [t.title for t in engine.store.tasks() if t.status == Status.DRAFT] == ["Build"]
    out = svc_call(engine, "plans.approve", plan_id=p.id)
    assert out["ok"] is True and out["task_id"] == planner.id
    built = next(t for t in engine.store.tasks() if t.title == "Build")
    assert built.status != Status.DRAFT
    # pause / resume clear a rate-limit pause too
    engine.store.set_setting("paused_until", 9e12)
    assert svc_call(engine, "project.pause")["mode"] == "paused"
    out = svc_call(engine, "project.resume")
    assert out["mode"] == "attended" and out["paused_until"] == 0
    edited = svc_call(engine, "tasks.edit", task_id=built.id, priority=4, deadline="2027-02-01")
    assert edited["priority"] == 4 and edited["deadline"] == "2027-02-01"


# ==== clients ===================================================================================
def test_connect_uses_a_local_engine_without_a_server(engine):
    client = service.connect(engine.repo, lambda: engine)
    assert isinstance(client, LocalClient) and client.served is False
    assert client.call("project.ping")["api_version"] == 1


class InProcessHttp(HttpClient):
    """HttpClient over the app in-process."""

    def __init__(self, test_client, key=""):
        super().__init__("http://127.0.0.1:8765", key=key)
        self.client = test_client
        self.paths = []

    def request(self, method, path, body=None, timeout=None):
        self.paths.append((method, path))
        headers = {"x-workgang-token": self.key} if self.key else {}
        r = self.client.request(method, path, json=body, headers=headers)
        data = r.json()
        if r.status_code >= 400:
            err = data["error"]
            raise ServiceError(err["code"], err["message"], err["details"])
        return data


def test_http_client_reaches_the_same_operations(engine):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient

    from workgang.server import create_app
    with TestClient(create_app(engine, start_engine=False, control_key="k3y"), base_url="http://127.0.0.1:8765") as c:
        http = InProcessHttp(c, key="k3y")
        assert http.call("project.ping")["repo"] == str(engine.repo)
        g = http.call("goals.create", {"title": "Over HTTP", "auto_plan": False})
        p = http.call("plans.create", {"goal_id": g["id"], "title": "P", "with_planner": False})
        t = http.call("tasks.create", {"plan_id": p["id"], "title": "Ext", "kind": "external", "priority": 2})
        assert http.call("tasks.list", {"status": ["blocked", "waiting_external"], "plan": p["id"]})["items"]
        assert http.call("tasks.cancel", {"task_id": t["id"]})["status"] == "cancelled"
        assert ("POST", f"/api/v1/tasks/{t['id']}/cancel") in http.paths
        with pytest.raises(ServiceError) as e:
            http.call("tasks.get", {"task_id": "T99"})
        assert e.value.code == "not_found"
        # without the control key a change is refused; call_with_fallback acts locally instead, after a warning
        bare = InProcessHttp(c)
        with pytest.raises(ServiceError) as e:
            bare.call("project.pause")
        assert e.value.code == "unauthorised"
        warned = []
        out = service.call_with_fallback(bare, "project.pause", None, lambda: engine, warn=warned.append)
        assert out["mode"] == "paused" and warned and "control key" in warned[0]
        assert bare.call("project.status")["mode"] == "paused"      # reads need no key


# ==== every core action from the CLI, without the GUI ===========================================
def wg(capsys, repo, *argv):
    cli.main([*argv, "--repo", str(repo)])
    return capsys.readouterr().out


def wg_fails(capsys, repo, *argv):
    with pytest.raises(SystemExit) as e:
        cli.main([*argv, "--repo", str(repo)])
    return e.value.code, capsys.readouterr().err


def test_cli_creates_goals_plans_and_tasks(engine, capsys):
    repo = engine.repo
    assert wg(capsys, repo, "goal", "Export", "--no-plan").strip() == "G1 created"
    assert wg(capsys, repo, "plan", "G1", "CSV", "--no-plan", "--scope", "src/**").strip() == "P1 created"
    out = wg(capsys, repo, "task", "P1", "Columns", "--kind", "grill", "--priority", "3", "--deadline", "2027-01-15")
    assert out.strip() == "T1 created (grill)"
    t = engine.store.task("T1")
    assert (t.priority, t.deadline) == (3, "2027-01-15")
    assert wg(capsys, repo, "task", "P1", "Exporter", "--after", "T1").strip() == "T2 created (build)"
    assert engine.store.task("T2").depends_on == ["T1"]
    assert wg(capsys, repo, "edit", "T2", "--title", "Writer", "--priority", "1", "--after", "").strip() == "T2 updated"
    t2 = engine.store.task("T2")
    assert (t2.title, t2.priority, t2.depends_on) == ("Writer", 1, [])
    snap = json.loads(wg(capsys, repo, "status", "--json"))
    assert snap["api_version"] == 1 and {x["id"] for x in snap["tasks"]} == {"T1", "T2"}
    code, err = wg_fails(capsys, repo, "plan", "G9", "Nope")
    assert code == 3 and "no goal G9" in err
    code, err = wg_fails(capsys, repo, "edit", "T2")
    assert code == 2 and "nothing to change" in err


def test_cli_task_actions(engine, capsys):
    repo = engine.repo
    p = a_plan(engine, scope=["src/**"])
    ext = engine.create_task(p.id, "Data", "external", "")
    assert "now cancelled" in wg(capsys, repo, "cancel", ext.id)
    assert "now ready" in wg(capsys, repo, "reopen", ext.id) or engine.store.task(ext.id).status != "cancelled"
    engine.refresh()
    assert engine.store.task(ext.id).status == Status.WAITING_EXTERNAL
    assert "now done" in wg(capsys, repo, "resolve", ext.id, "-m", "in data/x.csv")
    t = engine.create_task(p.id, "Work", "build", "")
    assert "widen" in wg(capsys, repo, "widen", t.id, "-m", "docs/**")
    assert "docs/**" in engine.store.task(t.id).scope
    engine.refresh()
    assert "message" in wg(capsys, repo, "message", t.id, "-m", "use the helper")
    assert "now rejected" in wg(capsys, repo, "action", t.id, "reject")
    out = json.loads(wg(capsys, repo, "reopen", t.id, "--json"))
    assert out["id"] == t.id and out["status"] != "rejected"
    failing = engine.create_task(p.id, "Fails", "build", "fake: fail boom")
    run(engine.wait_idle())
    assert engine.store.task(failing.id).status == Status.ERROR
    assert "retry" in wg(capsys, repo, "retry", failing.id, "-m", "try again")
    assert engine.store.task(failing.id).status != Status.ERROR
    assert "restart" in wg(capsys, repo, "restart", failing.id)
    code, err = wg_fails(capsys, repo, "cancel", "T99")
    assert code == 3 and "no task T99" in err


def test_cli_inbox_respond_and_reviews(engine, capsys):
    repo = engine.repo
    p = a_plan(engine)
    ext = engine.create_task(p.id, "Data", "external", "")
    items = json.loads(wg(capsys, repo, "inbox", "--json"))
    (item,) = [i for i in items if i["task_id"] == ext.id]
    assert item["task"]["title"] == "Data"
    assert wg(capsys, repo, "respond", str(item["id"]), '{"note": "here"}').strip() == "ok"
    assert engine.store.task(ext.id).status == Status.DONE
    code, err = wg_fails(capsys, repo, "respond", str(item["id"]), '{"note": "again"}')
    assert code == 4 and "already answered" in err
    assert json.loads(wg(capsys, repo, "inbox", "--all", "--json"))[0]["open"] is False
    # a review document: approve / changes / reject decide the task's open review item
    for verb in ("approve", "changes", "reject"):
        doc = engine.create_task(p.id, f"Doc {verb}", "review", f"fake: review .workgang/reviews/{verb}.md")
        run(engine.wait_idle())
        assert any(i.type == "review" for i in engine.store.inbox(task_id=doc.id))
        out = wg(capsys, repo, verb, doc.id, "-m", "see notes")
        assert f"{verb} sent" in out
        assert not any(i.type == "review" for i in engine.store.inbox(task_id=doc.id))
    code, err = wg_fails(capsys, repo, "approve", ext.id)
    assert code == 4 and "no open review" in err


def test_cli_approves_and_rejects_plans(engine, capsys):
    repo = engine.repo
    proposal = [{"key": "a", "title": "Build", "kind": "build", "scope": ["src/a/**"],
                 "acceptance": [{"id": "tests", "kind": "command", "command": "python -c pass"}]}]
    body = f"fake: propose {json.dumps(proposal)}\nfake: review .workgang/reviews/plan.md"
    p1, p2 = a_plan(engine, scope=["src/**"]), a_plan(engine, scope=["src/**"])
    engine.create_task(p1.id, "Plan", "plan", body)
    engine.create_task(p2.id, "Plan", "plan", body)
    run(engine.wait_idle())
    assert "approved" in wg(capsys, repo, "plan-approve", p1.id)
    assert "rejected" in wg(capsys, repo, "plan-reject", p2.id, "-m", "not now")
    by_plan = {t.plan_id: t for t in engine.store.tasks() if t.title == "Build"}
    assert by_plan[p1.id].status not in (Status.DRAFT, Status.REJECTED, Status.CANCELLED)
    assert p2.id not in by_plan or by_plan[p2.id].status != Status.READY
    code, err = wg_fails(capsys, repo, "plan-approve", p1.id)
    assert code == 4 and "no proposed tasks" in err


def test_cli_pause_resume_mode_and_rollback(engine, capsys):
    repo = engine.repo
    assert "paused" in wg(capsys, repo, "pause")
    assert str(engine.mode) == "paused"
    assert "resumed (unattended)" in wg(capsys, repo, "resume", "--mode", "unattended")
    assert "mode set to attended" in wg(capsys, repo, "mode", "attended")
    code, err = wg_fails(capsys, repo, "rollback", "T99")
    assert code == 3
