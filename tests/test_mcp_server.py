"""`workgang mcp`: the stdio MCP server for Claude Code sessions working beside Workgang."""
import io
import json
from pathlib import Path

from starlette.testclient import TestClient

from workgang import __version__, skills
from workgang.mcp_server import TOOLS, Project, Server, ToolError, find_project, serve
from workgang.server import create_app

ROOT = Path(__file__).resolve().parents[1]


def call(project, name, **args):
    res = Server(project).call_tool(name, args)
    text = res["content"][0]["text"]
    if res["isError"]:
        return ToolError(text)
    return json.loads(text)


class InProcessHttp:
    """Routes the MCP server's HTTP backend to the app in-process."""

    def __init__(self, engine):
        self.client = TestClient(create_app(engine, start_engine=False), base_url="http://127.0.0.1:8765")
        self.calls = []

    def alive(self):
        return True

    def call(self, method, path, body=None, timeout=30):
        self.calls.append((method, path))
        r = self.client.request(method, path, json=body)
        if r.status_code >= 400:
            raise ToolError(r.json().get("error", r.text))
        return r.json()


def test_protocol_round_trip(engine):
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "nope"},
        [{"jsonrpc": "2.0", "id": 4, "method": "ping"}],
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "status", "arguments": {}}},
    ]
    stdin = io.BytesIO(b"".join(json.dumps(m).encode() + b"\n" for m in lines) + b"not json\n")
    stdout = io.BytesIO()
    serve(Project(engine.repo), stdin, stdout)
    out = [json.loads(x) for x in stdout.getvalue().decode().splitlines()]
    assert len(out) == 6   # no reply to the notification
    init, listed, missing, batch, status, parse = out
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert init["result"]["serverInfo"] == {"name": "workgang", "title": "Workgang", "version": __version__}
    tools = listed["result"]["tools"]
    assert [t["name"] for t in tools] == [t.name for t in TOOLS]
    assert all(t["inputSchema"]["type"] == "object" and t["description"] for t in tools)
    assert missing["error"]["code"] == -32601
    assert batch == [{"jsonrpc": "2.0", "id": 4, "result": {}}]
    assert json.loads(status["result"]["content"][0]["text"])["served"] is False
    assert parse["error"]["code"] == -32700


def test_local_backend_plans_and_acts(engine):
    p = Project(engine.repo)
    g = call(p, "create_goal", title="Export", auto_plan=False)
    pl = call(p, "create_plan", goal_id=g["id"], title="CSV", with_planner=False, scope=["src/export/**"])
    a = call(p, "create_task", plan_id=pl["id"], title="Decide columns", kind="grill")
    b = call(p, "create_task", plan_id=pl["id"], title="Write exporter", depends_on=[a["id"]])
    ext = call(p, "create_task", plan_id=pl["id"], title="Sample data", kind="external")
    assert (engine.repo / ".workgang" / "plans" / pl["id"] / "tasks" / f"{b['id']}.md").is_file()

    s = call(p, "status")
    assert s["status_counts"] == {"ready": 1, "blocked": 1, "waiting_external": 1}
    assert [t["id"] for t in s["needs_attention"]] == [ext["id"]]
    assert [t["id"] for t in call(p, "list_tasks", status=["blocked"])] == [b["id"]]
    assert call(p, "edit_task", task_id=b["id"], priority=3)["priority"] == 3
    assert call(p, "get_task", task_id=b["id"])["task"]["priority"] == 3
    assert isinstance(call(p, "get_task", task_id="T99"), ToolError)
    assert isinstance(call(p, "edit_task", task_id=b["id"]), ToolError)
    assert isinstance(call(p, "task_action", task_id=b["id"], action="bogus"), ToolError)
    assert isinstance(call(p, "create_task", title="no plan"), ToolError)

    [item] = call(p, "inbox")
    assert item["type"] == "external" and item["task"]["id"] == ext["id"]
    assert call(p, "respond", item_id=item["id"], response={"note": "In data/sample.csv"}) == {"ok": True}
    assert call(p, "get_task", task_id=ext["id"])["task"]["status"] == "done"
    assert call(p, "set_mode", mode="paused") == {"mode": "paused"}
    assert call(p, "notes") == []


def test_http_backend_uses_the_running_server(engine):
    http = InProcessHttp(engine)
    p = Project(engine.repo, http=http)
    g = call(p, "create_goal", title="Served", auto_plan=False)
    pl = call(p, "create_plan", goal_id=g["id"], title="Plan", with_planner=False)
    t = call(p, "create_task", plan_id=pl["id"], title="Task", body="spec")
    assert call(p, "status")["served"] is True
    assert call(p, "edit_task", task_id=t["id"], title="Renamed")["title"] == "Renamed"
    assert call(p, "get_task", task_id=t["id"])["task"]["title"] == "Renamed"
    assert call(p, "inbox") == []
    assert call(p, "notes", plan_id=pl["id"]) == []
    assert isinstance(call(p, "task_action", task_id=t["id"], action="bogus"), ToolError)
    assert call(p, "set_mode", mode="unattended") == {"mode": "unattended"}
    assert engine.mode == "unattended"
    assert ("POST", "/api/tasks") in http.calls and ("PATCH", f"/api/tasks/{t['id']}") in http.calls


def test_uninitialised_repo(repo):
    sub = repo / "pkg"
    sub.mkdir()
    assert find_project(sub) == repo.resolve()   # the repo's top, even before it is set up
    (sub / ".workgang").mkdir()                    # a bare .workgang/ (like ~/.workgang) is not a project
    assert find_project(sub) == repo.resolve()
    p = Project(repo)
    assert call(p, "status")["initialised"] is False
    assert isinstance(call(p, "inbox"), ToolError)
    assert call(p, "init_project")["initialised"] is True
    assert (repo / ".workgang" / "config.toml").is_file()
    assert find_project(sub) == repo.resolve()


def test_plugin_starts_the_matching_version():
    cfg = json.loads((skills.PLUGIN_DIR / ".mcp.json").read_text(encoding="utf-8"))
    server = cfg["mcpServers"]["workgang"]
    assert server["command"] == "uvx"
    assert server["args"][:4] == ["--from", f"workgang=={__version__}", "workgang", "mcp"]
    assert "${CLAUDE_PROJECT_DIR}" in server["args"]


def test_orchestrate_skill_lists_every_tool():
    text = (skills.SKILLS_DIR / "workgang-orchestrate" / "SKILL.md").read_text(encoding="utf-8")
    for t in TOOLS:
        assert f"`{t.name}`" in text, t.name


def test_migrate_tools(engine, repo):
    (repo / "TODO.md").write_text("- [ ] Write docs\n- [x] Done thing\n", encoding="utf-8")
    project = Project(repo, http=None)
    project.http = lambda: None
    inv = call(project, "migrate_inventory")
    (src,) = inv["sources"]
    assert src["format"] == "checklist" and src["new"] == 1 and "Checklist in TODO.md" in inv["report"]
    res = call(project, "migrate_apply", only=["checklist"])
    assert len(res["tasks"]) == 1 and engine.store.task(res["tasks"][0]).title == "Write docs"
    assert call(project, "migrate_apply")["notes"] == ["nothing new to import"]
    serving = Project(repo)
    serving.http = lambda: object()
    err = call(serving, "migrate_apply")
    assert isinstance(err, ToolError) and "workgang serve" in str(err)
