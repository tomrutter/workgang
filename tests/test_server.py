import json
import os
import time
from pathlib import Path

import pytest

httpx = pytest.importorskip("httpx")
from starlette.testclient import TestClient  # noqa: E402

from workgang.server import create_app  # noqa: E402

LOCAL = "http://127.0.0.1:8765"


def test_api_roundtrip(engine):
    app = create_app(engine, start_engine=False)
    with TestClient(app, base_url=LOCAL) as c:
        g = c.post("/api/goals", json={"title": "G", "auto_plan": False}).json()
        p = c.post("/api/plans", json={"goal_id": g["id"], "title": "P", "with_planner": False}).json()
        t = c.post("/api/tasks", json={"plan_id": p["id"], "title": "T", "kind": "external"}).json()
        engine.refresh()
        state = c.get("/api/state").json()
        assert state["tasks"][0]["status"] == "waiting_external"
        (item,) = c.get("/api/inbox").json()
        assert c.post(f"/api/inbox/{item['id']}/respond", json={"note": "here"}).json()["ok"] is True
        assert c.get(f"/api/tasks/{t['id']}").json()["task"]["status"] == "done"
        assert c.put("/api/settings", json={"mode": "unattended"}).json()["mode"] == "unattended"
        assert c.patch(f"/api/plans/{p['id']}", json={"scope": ["packages/api/"]}).json()["scope"] == ["packages/api/**"]
        t2 = c.post("/api/tasks", json={"plan_id": p["id"], "title": "S", "scope": ["packages/web/**"]}).json()
        assert t2["scope"] == ["packages/web/**"]
        assert c.patch(f"/api/tasks/{t2['id']}", json={"scope": []}).json()["scope"] == []
        caps = c.put("/api/caps", json={"mode": "unattended", "max_tasks": 3, "max_usd": 2.5,
                                        "session_budget_usd": 0.75}).json()
        assert caps["caps"]["unattended"]["max_tasks"] == 3 and caps["session_budget_usd"] == 0.75
        assert c.post("/api/caps/reset", json={"mode": "unattended"}).json()["caps"]["used_usd"] == 0
        assert "by_area" in c.get("/api/ledger/costs").json()
        assert isinstance(c.get("/api/ledger/commits").json(), list)
        assert ".workgang/context/global.md" in c.get("/api/docs").json()
        assert c.get("/api/docs/file", params={"path": "../../etc/passwd"}).status_code == 404
        assert c.post("/api/tasks", json={"plan_id": p["id"], "title": "x", "depends_on": ["nope"]}).status_code == 400


def test_token_required(engine):
    app = create_app(engine, token="s3cret", start_engine=False)
    with TestClient(app, base_url=LOCAL) as c:
        assert c.get("/api/state").status_code == 401
        assert c.get("/api/state", headers={"x-workgang-token": "s3cret"}).status_code == 200


# ---- cross-site requests, DNS rebinding, secrets, file routes -------------------------------------
def test_cross_origin_writes_refused(engine):
    app = create_app(engine, start_engine=False, port=8765)
    with TestClient(app, base_url=LOCAL) as c:
        body = '{"title": "G", "auto_plan": false}'
        # a cross-site page: text/plain needs no CORS preflight, and its Origin is foreign
        r = c.post("/api/goals", content=body, headers={"content-type": "text/plain", "origin": "https://evil.test"})
        assert r.status_code == 403 and "cross-origin" in r.json()["error"]
        r = c.post("/api/goals", content=body, headers={"content-type": "application/json",
                                                         "origin": "https://evil.test"})
        assert r.status_code == 403
        assert c.post("/api/goals", content=body, headers={"content-type": "application/json",
                                                            "origin": "null"}).status_code == 403
        # same origin but no JSON content type
        r = c.post("/api/goals", content=body, headers={"content-type": "text/plain", "origin": LOCAL})
        assert r.status_code == 403 and "application/json" in r.json()["error"]
        assert c.post("/api/goals", content=body, headers={"content-type": "application/x-www-form-urlencoded"}
                      ).status_code == 403
        assert c.put("/api/settings", content='{"mode": "unattended"}').status_code == 403   # no content type
        assert engine.store.goals() == []
        # what the bundled UI, the Vite dev server, the MCP client and curl send
        for origin in (LOCAL, "http://localhost:8765", "http://[::1]:8765", "http://localhost:5173", None):
            headers = {"origin": origin} if origin else {}
            r = c.post("/api/goals", json={"title": f"G {origin}", "auto_plan": False}, headers=headers)
            assert r.status_code == 201, (origin, r.text)
        assert c.post("/api/goals", json={"title": "x", "auto_plan": False},
                      headers={"origin": "http://localhost:9999"}).status_code == 403
        assert c.post("/api/prs/poll").status_code == 200            # no body: no content type needed
        assert c.put("/api/settings", json={"mode": "attended"},
                     headers={"content-type": "application/json; charset=utf-8"}).status_code == 200
        # cross-origin GETs are harmless (the browser won't let the page read them)
        assert c.get("/api/state", headers={"origin": "https://evil.test"}).status_code == 200


def test_dns_rebinding_host_check(engine):
    app = create_app(engine, start_engine=False, port=8765)
    with TestClient(app, base_url="http://evil.test:8765") as c:
        r = c.get("/api/state")
        assert r.status_code == 403 and "server.allowed_hosts" in r.json()["error"]
        assert c.get("/").status_code == 403
        # the attacker's page is same-origin with itself: the Host check is what stops it
        assert c.post("/api/goals", json={"title": "x"}, headers={"origin": "http://evil.test:8765"}).status_code == 403
    for base in ("http://localhost:8765", "http://[::1]:8765", "http://100.64.1.2:8765"):
        with TestClient(app, base_url=base) as c:
            assert c.get("/api/state").status_code == 200, base
            assert c.post("/api/goals", json={"title": base, "auto_plan": False},
                          headers={"origin": base}).status_code == 201, base
    engine.config.data["server"]["allowed_hosts"] = ["Box.Tailnet.ts.net"]
    with TestClient(create_app(engine, start_engine=False), base_url="http://box.tailnet.ts.net:8765") as c:
        assert c.get("/api/state").status_code == 200
    with TestClient(create_app(engine, start_engine=False, host="wg.lan"), base_url="http://wg.lan:8765") as c:
        assert c.get("/api/state").status_code == 200
    engine.config.data["server"]["allowed_hosts"] = ["*"]
    with TestClient(create_app(engine, start_engine=False), base_url="http://anything.test:8765") as c:
        assert c.get("/api/state").status_code == 200


def test_websocket_origin_and_host_checked(engine):
    from starlette.websockets import WebSocketDisconnect

    app = create_app(engine, start_engine=False, port=8765)
    with TestClient(app, base_url=LOCAL) as c:
        with c.websocket_connect("ws://127.0.0.1:8765/ws/events", headers={"origin": LOCAL}) as ws:
            assert ws.receive_json()["type"] == "hello"
        with pytest.raises(WebSocketDisconnect) as e, \
                c.websocket_connect("ws://127.0.0.1:8765/ws/events", headers={"origin": "https://evil.test"}) as ws:
            ws.receive_json()
        assert e.value.code == 4403
        with pytest.raises(WebSocketDisconnect), \
                c.websocket_connect("ws://127.0.0.1:8765/ws/term/T1", headers={"origin": "https://evil.test"}) as ws:
            ws.receive_json()
    with TestClient(app, base_url="http://evil.test:8765") as c, pytest.raises(WebSocketDisconnect), \
            c.websocket_connect("ws://evil.test:8765/ws/events") as ws:
        ws.receive_json()


def test_settings_redacts_secrets(engine):
    cfg = engine.config.data
    cfg["server"]["token"] = "tok-123"
    cfg["notify"]["webhook_url"] = "https://hooks.example.com/T000/SECRET"
    cfg["notify"]["webhook_url_env"] = "WG_HOOK"
    cfg["claude"]["base_url"] = "https://user:pa55@gateway.example.com/v1"
    cfg["claude"]["api_key_env"] = "MY_KEY"
    cfg["agents"] = {"codex": {"type": "cli", "command": ["codex"], "env": {"OPENAI_API_KEY": "sk-live"}}}
    app = create_app(engine, token="tok-123", start_engine=False)
    with TestClient(app, base_url=LOCAL) as c:
        h = {"x-workgang-token": "tok-123"}
        r = c.get("/api/settings", headers=h)
        text = r.text
        for secret in ("tok-123", "SECRET", "pa55", "sk-live"):
            assert secret not in text, secret
        s = r.json()
        assert s["token_set"] is True
        assert s["config"]["server"]["token"] == "***"
        assert s["config"]["notify"]["webhook_url"] == "***"
        assert s["config"]["notify"]["webhook_url_env"] == "WG_HOOK"       # names of variables are kept
        assert s["config"]["claude"]["api_key_env"] == "MY_KEY"
        assert s["config"]["claude"]["base_url"] == "https://***@gateway.example.com/v1"
        assert s["config"]["agents"]["codex"]["env"] == {"OPENAI_API_KEY": "***"}
        assert s["config"]["gate"]["commands"] == cfg["gate"]["commands"]
        # sending the redacted settings back changes nothing secret
        assert c.put("/api/settings", json=s, headers=h).status_code == 200
        assert engine.config.get("server.token") == "tok-123"
        assert engine.config.get("notify.webhook_url") == "https://hooks.example.com/T000/SECRET"
    with TestClient(create_app(engine, start_engine=False), base_url=LOCAL) as c:
        engine.config.data["server"]["token"] = ""
        s = c.get("/api/settings").json()
        assert s["token_set"] is False and s["config"]["server"]["token"] == ""


def test_docs_file_serves_only_markdown_the_docs_browser_lists(engine):
    """L1 (T127): the docs browser serves Markdown only, never `.env`, git's config or a file behind a `.md` link."""
    repo = engine.repo
    (repo / ".env").write_text("API_KEY=sk-live-secret\n")
    (repo / "notes.md").write_text("notes\n")
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "README.md").write_text("vendored\n")
    link = repo / "env.md"
    try:
        link.symlink_to(repo / ".env")
    except (OSError, NotImplementedError):     # Windows without the symlink privilege
        link = None
    app = create_app(engine, start_engine=False)
    with TestClient(app, base_url=LOCAL) as c:
        assert c.get("/api/docs/file", params={"path": "notes.md"}).text == "notes\n"
        for path in (".env", ".git/config", "node_modules/pkg/README.md", *(["env.md"] if link else [])):
            r = c.get("/api/docs/file", params={"path": path})
            assert r.status_code == 404 and "sk-live-secret" not in r.text, path


def test_docs_file_stays_inside_the_repo(engine, tmp_path):
    repo = engine.repo
    sibling = repo.parent / f"{repo.name}-other"
    sibling.mkdir()
    (sibling / "secret.md").write_text("sibling secret\n")
    (repo / "docs").mkdir()
    (repo / "docs" / "ok.md").write_text("fine\n")
    app = create_app(engine, start_engine=False)
    with TestClient(app, base_url=LOCAL) as c:
        assert c.get("/api/docs/file", params={"path": "docs/ok.md"}).text == "fine\n"
        r = c.get("/api/docs/file", params={"path": f"../{sibling.name}/secret.md"})
        assert r.status_code == 404 and "sibling secret" not in r.text
        assert c.get("/api/docs/file", params={"path": str(sibling / "secret.md")}).status_code == 404
        r = c.get("/api/tasks/T1/review", params={"path": f"../{sibling.name}/secret.md"})
        assert r.status_code == 404 and "sibling secret" not in r.text


def test_grants_list_and_revoke(engine):
    g = engine.grant_permission(pattern="Bash(make clean*)", scope="project", kind="build", by="Tom")
    app = create_app(engine, start_engine=False)
    with TestClient(app, base_url=LOCAL) as c:
        (row,) = c.get("/api/grants").json()
        assert row["id"] == g.id and row["state"] == "active" and row["granted_by"] == "Tom"
        assert c.get("/api/settings").json()["granted_permissions"] == {"build": ["Bash(make clean*)"]}
        out = c.post(f"/api/grants/{g.id}/revoke", json={"reason": "done"}).json()
        assert out["grant"]["state"] == "revoked"
        assert c.get("/api/grants").json() == [] and len(c.get("/api/grants?all=1").json()) == 1
        assert c.post("/api/grants/999/revoke", json={}).status_code == 404


def test_revoking_a_grant_reaches_a_running_session_at_its_next_tool_call(engine):
    """T32: a grant revoked from the Permissions page (the HTTP API) while a session runs stops matching at
    that session's next tool call; the call before it ran on the grant."""
    import asyncio

    from conftest import run

    from workgang.models import Status
    g = engine.grant_permission(pattern="Bash(make clean*)", scope="project", by="Tom")
    p = engine.create_plan(engine.create_goal("G", "", auto_plan=False).id, "P", "", with_planner=False)
    t = engine.create_task(p.id, "Clean twice", "build",
                           "fake: permission make clean\nfake: wait_mail 60\nfake: permission make clean -q")
    transport = httpx.ASGITransport(app=create_app(engine, start_engine=False))

    async def go():
        idle = asyncio.create_task(engine.wait_idle())
        for _ in range(500):                                   # the first call ran on the grant
            if engine.store.grant(g.id).uses:
                break
            await asyncio.sleep(0.01)
        assert engine.store.grant(g.id).uses == 1 and engine.store.task(t.id).status == Status.RUNNING
        async with httpx.AsyncClient(transport=transport, base_url=LOCAL) as c:
            active = (await c.get("/api/grants", params={"task": t.id})).json()
            assert [x["id"] for x in active] == [g.id] and active[0]["uses"] == 1
            r = await c.post(f"/api/grants/{g.id}/revoke", json={"reason": "no more cleaning", "by": "Tom"})
            assert r.status_code == 200 and r.json()["grant"]["state"] == "revoked"
            assert (await c.get("/api/grants")).json() == []
            (row,) = (await c.get("/api/grants", params={"all": "1"})).json()
            assert row["state"] == "revoked" and row["revoked_by"] == "Tom" and row["uses"] == 1
        engine.send_message(t.id, "carry on")   # only now does the session make its next tool call
        await idle

    run(go())
    assert engine.store.task(t.id).status == Status.NEEDS_INPUT   # the next call has to ask again
    assert engine.store.grant(g.id).uses == 1
    (item,) = [i for i in engine.store.inbox(task_id=t.id) if i.type == "permission"]
    assert "make clean -q" in json.dumps(item.payload)


def test_cli_grants_lists_filters_and_revokes(engine, capsys):
    from workgang import cli
    p = engine.create_plan(engine.create_goal("G", "", auto_plan=False).id, "P", "", with_planner=False)
    t = engine.create_task(p.id, "Wait", "external")
    other = engine.create_task(p.id, "Other", "external")
    proj = engine.grant_permission(pattern="Bash(make clean*)", scope="project", kind="external", by="Tom",
                                   expires_at=time.time() + 3600)
    mine = engine.grant_permission(pattern="Bash(npm test*)", scope="task", scope_ref=t.id, by="Ann")
    repo = str(engine.repo)
    cli.main(["grants", "--repo", repo])
    out = capsys.readouterr().out
    assert f"#{proj.id}" in out and "Bash(make clean*)" in out and "[project (external tasks)]" in out
    assert "granted by Tom" in out and "expires " in out and f"[task {t.id}]" in out and "no expiry" in out
    cli.main(["grants", "--repo", repo, "--task", other.id, "--json"])
    assert [g["id"] for g in json.loads(capsys.readouterr().out)] == [proj.id]
    cli.main(["grants", "revoke", str(mine.id), "--repo", repo, "--reason", "done"])
    assert f"revoked grant #{mine.id}" in capsys.readouterr().out
    cli.main(["grants", "--repo", repo, "--revoke", str(proj.id)])
    capsys.readouterr()
    assert engine.list_grants() == []                          # the other engine sees it at once
    cli.main(["grants", "--repo", repo])
    assert "No active grants" in capsys.readouterr().out
    cli.main(["grants", "--repo", repo, "--all", "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert {g["id"]: g["state"] for g in rows} == {proj.id: "revoked", mine.id: "revoked"}
    cli.main(["grants", "--repo", repo, "--all"])
    assert "revoked by " in capsys.readouterr().out
    for argv in (["grants", "revoke", "999"], ["grants", "--task", "T999"], ["grants", "revoke"], ["grants", "7"]):
        with pytest.raises(SystemExit):
            cli.main([*argv, "--repo", repo])


# ---- acceptance status in the API, the CLI and MCP (T17) ---------------------------------------------
CHECKS_T17 = [
    {"id": "unit", "command": "python -c \"print('all good')\""},
    {"id": "lint", "command": "python -c \"import sys; print('boom'); sys.exit(3)\"", "required": False},
    {"id": "looks", "kind": "human", "description": "Looks right"},
    {"id": "style", "kind": "review", "description": "Reads well"},
]


def _checked_task(engine):
    from conftest import run
    g = engine.create_goal("G", "", auto_plan=False)
    p = engine.create_plan(g.id, "P", "", with_planner=False)
    t = engine.create_task(p.id, "Build", "build", "fake: write src/x.txt x\nfake: commit x", acceptance=CHECKS_T17)
    plain = engine.create_task(p.id, "No checks", "external")
    run(engine.wait_idle())   # gate runs the command checks, then waits on the human one
    return t, plain


def test_task_detail_and_board_show_acceptance_evidence_and_waivers(engine):
    t, plain = _checked_task(engine)
    with TestClient(create_app(engine, start_engine=False), base_url=LOCAL) as c:
        acc = c.get(f"/api/tasks/{t.id}").json()["acceptance"]
        by = {x["id"]: x for x in acc["checks"]}
        assert [x["id"] for x in acc["checks"]] == ["unit", "lint", "looks", "style"]
        assert by["unit"]["state"] == "passed" and by["unit"]["outcome"] == "passed"
        ev = by["unit"]["evidence"]
        assert ev["sha"] == acc["head"] and ev["exit_code"] == 0 and "all good" in ev["output"] and not ev["stale"]
        assert ev["log_path"].startswith(f".workgang/evidence/{t.id}/") and ev["finished_at"]
        assert by["lint"]["state"] == "failed" and by["lint"]["evidence"]["exit_code"] == 3 and not by["lint"]["required"]
        assert by["looks"]["state"] == "awaiting_human" and by["looks"]["outcome"] == "pending"
        (item,) = [i for i in engine.store.inbox(task_id=t.id) if i.type == "check"]
        assert by["looks"]["inbox_id"] == item.id
        assert by["style"]["outcome"] == "advisory" and by["style"]["evidence"] is None
        assert acc["summary"] == {"state": "pending", "total": 4, "required": 2, "required_ok": 1, "passed": 1,
                                  "failed": 1, "waived": 0, "pending": 1, "advisory": 1, "awaiting_human": 1}
        # the full log, and nothing outside the evidence folder
        log = c.get(f"/api/tasks/{t.id}/evidence/{by['lint']['evidence']['id']}/log")
        assert log.status_code == 200 and "boom" in log.text
        assert c.get(f"/api/tasks/{t.id}/evidence/9999/log").status_code == 404
        assert c.get(f"/api/tasks/{plain.id}/evidence/{ev['id']}/log").status_code == 404   # another task's row
        tasks = {x["id"]: x for x in c.get("/api/state").json()["tasks"]}
        assert tasks[t.id]["acceptance_summary"]["state"] == "pending"
        assert "acceptance_summary" not in tasks[plain.id]
        assert c.get(f"/api/tasks/{plain.id}").json()["acceptance"]["checks"] == []
        # a waiver shows who and why, and the badge turns green
        r = c.post(f"/api/tasks/{t.id}/checks/looks/waive", json={"reason": "eyeballed it", "by": "Tom"})
        assert r.status_code == 200
        looks = {x["id"]: x for x in r.json()["report"]["checks"]}["looks"]
        assert looks["state"] == "waived" and looks["waiver"]["by"] == "Tom"
        assert looks["waiver"]["reason"] == "eyeballed it" and looks["waiver"]["at"]
        # the waiver resumes the merge in the background: wait for it to land before reading the badge
        import time
        deadline = time.monotonic() + 30
        while True:
            row = {x["id"]: x for x in c.get("/api/state").json()["tasks"]}[t.id]   # order is not guaranteed
            if row["status"] not in ("merging", "validating") or time.monotonic() > deadline:
                break
            time.sleep(0.1)
        assert row["status"] == "done" and row["acceptance_summary"]["state"] == "passed"


def test_a_new_commit_makes_command_evidence_stale(engine):
    from conftest import git
    t, _ = _checked_task(engine)
    wt = engine.git.worktree_path(t.id)
    (wt / "later.txt").write_text("later\n")
    git(wt, "add", "-A")
    git(wt, "commit", "-m", "later")
    with TestClient(create_app(engine, start_engine=False), base_url=LOCAL) as c:
        acc = c.get(f"/api/tasks/{t.id}").json()["acceptance"]
    unit = {x["id"]: x for x in acc["checks"]}["unit"]
    assert unit["state"] == "stale" and unit["outcome"] == "pending"
    assert unit["evidence"]["stale"] and unit["evidence"]["sha"] != acc["head"] and unit["stale_runs"] == 1


def test_cli_checks_show_and_status_print_acceptance(engine, capsys):
    import json

    from conftest import run

    from workgang import cli
    t, _ = _checked_task(engine)
    run(engine.waive_check(t.id, "looks", "eyeballed it", by="Tom"))
    repo = str(engine.repo)
    cli.main(["checks", t.id, "--repo", repo])
    out = capsys.readouterr().out
    assert "unit" in out and "passed" in out and "exit 0" in out and f".workgang/evidence/{t.id}/" in out
    assert "lint" in out and "exit 3" in out and "| boom" in out          # a failing check's output tail
    assert "waived by Tom" in out and "eyeballed it" in out and "advisory" in out
    cli.main(["show", t.id, "--repo", repo])
    out = capsys.readouterr().out
    assert out.startswith(f"{t.id} Build") and "Acceptance (" in out
    cli.main(["checks", t.id, "--repo", repo, "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert {x["id"]: x["state"] for x in doc["checks"]}["looks"] == "waived"
    cli.main(["status", "--repo", repo])
    assert "checks: " in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["checks", "T999", "--repo", repo])


def test_mcp_get_task_includes_acceptance(engine):
    from workgang.mcp_server import Project, Server
    t, _ = _checked_task(engine)
    res = Server(Project(engine.repo)).call_tool("get_task", {"task_id": t.id})
    import json
    doc = json.loads(res["content"][0]["text"])
    assert {x["id"]: x["state"] for x in doc["acceptance"]["checks"]}["looks"] == "awaiting_human"


# ---- backend capabilities in the API (T42) ----------------------------------------------------------
def _limited_agents(engine):
    engine.config.data["agents"] = {
        "codex": {"type": "cli", "preset": "codex"},
        "full": {"type": "fake", "capabilities": {"takeover": True}},
    }


def test_agents_endpoint_lists_capabilities_and_gaps(engine):
    _limited_agents(engine)
    app = create_app(engine, start_engine=False)
    with TestClient(app, base_url=LOCAL) as c:
        out = c.get("/api/agents").json()
        rows = {a["name"]: a for a in out["agents"]}
        assert out["default"] == "fake" and rows["fake"]["default"] and rows["fake"]["key"] == ""
        assert set(rows) == {"fake", "codex", "full"}
        fake, codex = rows["fake"]["capabilities"], rows["codex"]["capabilities"]
        assert fake["takeover"] is False and fake["resume"] is True
        assert [g["capability"] for g in fake["unavailable"]] == ["takeover"]
        gaps = {g["capability"]: g for g in codex["unavailable"]}
        assert {"takeover", "live_questions", "summarise", "tool_gating", "efforts"} <= set(gaps)
        assert "plain shell" in gaps["takeover"]["effect"] and gaps["live_messages"]["value"] == "none"
        assert "spending is unknown" in gaps["usage"]["effect"]
        assert rows["full"]["capabilities"]["unavailable"] == []
        assert "takeover" in out["fields"] and out["fields"]["takeover"]["meaning"]
        assert out["reviewer"] == {"name": "fake", "on": False, "error": ""}


def test_task_detail_and_snapshot_carry_capabilities(engine):
    _limited_agents(engine)
    app = create_app(engine, start_engine=False)
    with TestClient(app, base_url=LOCAL) as c:
        g = c.post("/api/goals", json={"title": "G", "auto_plan": False}).json()
        p = c.post("/api/plans", json={"goal_id": g["id"], "title": "P", "with_planner": False}).json()
        t = c.post("/api/tasks", json={"plan_id": p["id"], "title": "T", "agent": "codex"}).json()
        d = c.get(f"/api/tasks/{t['id']}").json()
        assert d["capabilities"]["takeover"] is False and d["capabilities"]["live_messages"] == "none"
        assert any(x["capability"] == "takeover" for x in d["capabilities"]["unavailable"])
        snap = c.get("/api/state").json()
        assert set(snap["agent_capabilities"]) == {"", "codex"}
        assert snap["agent_capabilities"]["codex"]["reviewer"] is True


def test_takeover_terminal_resumes_only_with_the_takeover_capability(engine, monkeypatch):
    import asyncio

    from workgang import server

    started: list[list[str]] = []

    class Pty:
        def __init__(self, argv, cwd, cols=120, rows=32, env=None):
            self.argv, self.queue = argv, asyncio.Queue()

        async def start(self):
            started.append(self.argv)
            self.queue.put_nowait(None)

        def write(self, data): ...
        def resize(self, cols, rows): ...
        def close(self): ...

    monkeypatch.setattr(server, "PtySession", Pty)
    _limited_agents(engine)
    engine.config.data["claude"]["runner"] = "claude"      # a real default backend: only the capability decides
    plan = engine.create_plan(engine.create_goal("G", auto_plan=False).id, "P", with_planner=False)
    tasks = {}
    for agent in ("codex", "full"):
        t = engine.create_task(plan.id, f"T {agent}", "build", agent=agent)
        engine.store.update_task(t.id, session_id=f"sess-{agent}")
        tasks[agent] = t.id
    app = create_app(engine, start_engine=False, port=8765)
    with TestClient(app, base_url=LOCAL) as c:
        for agent, tid in tasks.items():
            with c.websocket_connect(f"ws://127.0.0.1:8765/ws/term/{tid}", headers={"origin": LOCAL}) as ws:
                msg = ws.receive_json()
                assert msg["type"] == "started" and msg["resumed"] is (agent == "full")
    codex_argv, full_argv = started
    assert "--resume" not in codex_argv and not any("sess-" in a for a in codex_argv)   # a plain shell
    assert full_argv[-2:] == ["--resume", "sess-full"]


# ---- task gate, integration gate, reviewer and human acceptance shown apart (T20) -------------------------------
def test_gates_and_failed_candidates_are_shown_separately(engine, repo, tmp_path):
    from conftest import run
    from test_integration_gate import A, B, not_both, queued_together
    from test_merge_ops import plan_of
    not_both(engine, tmp_path)
    engine.config.data["gate"]["integration_batch_max"] = 2
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build", A)
    b = engine.create_task(p.id, "B", "build", B)
    run(queued_together(engine, a.id, b.id))
    with TestClient(create_app(engine, start_engine=False, control_key=""), base_url=LOCAL) as c:
        ga = c.get(f"/api/tasks/{a.id}").json()["gates"]
        assert ga["task"]["state"] == "passed" and ga["task"]["sha"]
        assert ga["integration"]["state"] == "passed" and ga["integration"]["op_id"]
        assert ga["integration"]["checks"] and ga["integration"]["checks"][0]["status"] == "passed"
        assert ga["review"]["state"] == "off" and ga["human"]["state"] == "off"
        # the batch both were in failed: kept, listed on both task pages with its branch, logs and command
        (cand,) = [x for x in ga["integration"]["failed_candidates"]]
        assert cand["branch"] == f"workgang/int/{cand['id']}" and cand["branch_exists"]
        assert cand["candidate_json"] and cand["failing"] and cand["inspect"].endswith(cand["branch"])
        assert [x["task_id"] for x in cand["tasks"]] == [a.id, b.id]
        gb = c.get(f"/api/tasks/{b.id}").json()["gates"]
        assert gb["task"]["state"] == "passed"        # its own gate passed; the integration gate failed
        assert gb["integration"]["state"] == "failed"
        assert cand["id"] in [x["id"] for x in gb["integration"]["failed_candidates"]]
        log_name = next(f for f in cand["files"] if f.endswith(".log"))
        r = c.get(f"/api/integration/{cand['id']}/files/{log_name}")
        assert r.status_code == 200
        assert c.get(f"/api/integration/{cand['id']}/files/nope.log").status_code == 404
        assert "integration_commands" not in c.get(f"/api/integration/{cand['id']}/files/..%2F..%2F..%2Fconfig.toml").text
        assert c.get(f"/api/integration/{a.id}/files/candidate.json").status_code == 404
        overview = c.get("/api/integration").json()
        assert overview["enabled"] and overview["batch_max"] == 2
        assert cand["id"] in [x["id"] for x in overview["failed"]]
        snap = c.get("/api/state").json()
        tasks = {x["id"]: x for x in snap["tasks"]}
        assert tasks[a.id]["gates"]["integration"]["state"] == "passed"
        assert tasks[b.id]["gates"]["integration"]["failed_candidates"]
        assert "checks" not in tasks[a.id]["gates"]["integration"]    # the board gets the short form
        assert snap["integration"]["enabled"] and snap["integration"]["failed"] >= 1


def test_gates_off_without_integration_and_human_gate_from_checks(engine):
    t, plain = _checked_task(engine)
    with TestClient(create_app(engine, start_engine=False), base_url=LOCAL) as c:
        g = c.get(f"/api/tasks/{t.id}").json()["gates"]
        assert g["task"]["state"] == "passed" and g["integration"]["state"] == "off"
        assert g["human"]["state"] == "pending" and g["human"]["awaiting_human"] == 1
        c.post(f"/api/tasks/{t.id}/checks/looks/waive", json={"reason": "fine", "by": "Tom"})
        g = c.get(f"/api/tasks/{t.id}").json()["gates"]
        assert g["human"]["state"] == "passed" and g["human"]["waived"] == 1
        assert c.get("/api/integration").json()["enabled"] is False
        assert "gates" not in {x["id"]: x for x in c.get("/api/state").json()["tasks"]}[plain.id]


# ---- /api/v1 from the service registry (T52), legacy /api/... as aliases ---------------------------------------
def test_v1_round_trip_and_error_shape(engine):
    from workgang.service import OPERATIONS
    app = create_app(engine, start_engine=False)
    paths = {(r.path, m) for r in app.routes if getattr(r, "methods", None) for m in r.methods}
    for o in OPERATIONS:
        assert (f"/api/v1{o.path}", o.method) in paths, o.name
    with TestClient(app, base_url=LOCAL) as c:
        assert c.get("/api/v1/ping").json()["api_version"] == 1
        g = c.post("/api/v1/goals", json={"title": "G", "auto_plan": False})
        assert g.status_code == 201 and "deprecation" not in g.headers
        p = c.post("/api/v1/plans", json={"goal_id": g.json()["id"], "title": "P", "with_planner": False}).json()
        t = c.post("/api/v1/tasks", json={"plan_id": p["id"], "title": "T", "kind": "external",
                                          "deadline": "2027-03-01"}).json()
        assert t["deadline"] == "2027-03-01"
        engine.refresh()
        assert c.get("/api/v1/status").json()["api_version"] == 1
        listed = c.get("/api/v1/tasks", params={"status": "waiting_external,ready", "plan": p["id"]}).json()
        assert [x["id"] for x in listed["items"]] == [t["id"]]
        got = c.get(f"/api/v1/tasks/{t['id']}", params={"events": 1}).json()
        assert len(got["events"]["items"]) == 1 and got["merge_ops"] == []
        (item,) = c.get("/api/v1/inbox").json()["items"]
        out = c.post(f"/api/v1/inbox/{item['id']}/respond", json={"response": {"note": "here"}}).json()
        assert out == {"ok": True, "applied": [], "skipped": [], "standing": False}
        assert c.put("/api/v1/mode", json={"mode": "unattended"}).json()["mode"] == "unattended"
        assert c.post("/api/v1/pause").json()["mode"] == "paused"
        assert c.post("/api/v1/resume", json={}).json()["mode"] == "attended"
        t2 = c.post("/api/v1/tasks", json={"plan_id": p["id"], "title": "S"}).json()
        assert c.post(f"/api/v1/tasks/{t2['id']}/cancel", json={}).json()["status"] == "cancelled"
        assert c.patch(f"/api/v1/tasks/{t2['id']}", json={"priority": 2}).json()["priority"] == 2
        # errors: {"error": {"code", "message", "details"}} with the status of their class
        r = c.get("/api/v1/tasks/T99")
        assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
        assert r.json()["error"]["details"] == {"kind": "task", "id": "T99"}
        r = c.post("/api/v1/tasks", json={"plan_id": p["id"], "title": "x", "colour": "red"})
        assert r.status_code == 400 and r.json()["error"]["details"]["field"] == "colour"
        r = c.post("/api/v1/goals", content="{not json", headers={"content-type": "application/json"})
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
        r = c.post(f"/api/v1/tasks/{t['id']}/review", json={"verdict": "approve"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "no_open_item"
        assert c.get("/api/v1/tasks", params={"bogus": "1"}).status_code == 400
        # the legacy aliases keep the string error shape and say they are deprecated
        r = c.get("/api/tasks/T99")
        assert r.status_code == 404 and isinstance(r.json()["error"], str) and r.headers["deprecation"] == "true"
        assert isinstance(c.get("/api/inbox").json(), list)
        assert isinstance(c.get(f"/api/tasks/{t['id']}/events").json(), list)


def test_v1_keeps_the_control_key_and_the_request_guard(engine):
    app = create_app(engine, start_engine=False, port=8765, control_key="k3y")
    with TestClient(app, base_url=LOCAL) as c:
        assert c.get("/api/v1/status").status_code == 200          # reads need no key
        assert c.get("/api/v1/settings").json()["config"]
        r = c.post("/api/v1/pause")
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthorised"
        assert c.post("/api/v1/pause", headers={"x-workgang-token": "k3y"}).status_code == 200
        r = c.post("/api/v1/resume", json={}, headers={"x-workgang-token": "k3y", "origin": "https://evil.test"})
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden_origin"
        r = c.put("/api/settings", json={"max_parallel": 3})            # legacy shape on the alias
        assert r.status_code == 401 and "control key" in r.json()["error"]


# ---- the OpenAPI document and the reference docs (T53) -------------------------------------------------------------
ROOT = Path(__file__).resolve().parents[1]
OPENAPI_FILE = ROOT / "docs" / "openapi.json"
GENERATED_DOCS = [ROOT / "docs" / "api.md",
                  ROOT / "src" / "workgang" / "claude_plugin" / "skills" / "workgang-orchestrate" / "http-api.md"]


def test_api_schema_served_matches_the_committed_one_and_the_docs(engine):
    """docs/openapi.json and the operations tables are what the code serves. After a deliberate API change,
    WORKGANG_UPDATE_API_DOCS=1 rewrites them (and the diff is checked against the policy in docs/api.md)."""
    from workgang import service
    app = create_app(engine, start_engine=False)
    with TestClient(app, base_url=LOCAL) as c:
        r = c.get("/api/v1/openapi.json")
        assert r.status_code == 200 and "deprecation" not in r.headers
        served = r.json()
    if os.environ.get("WORKGANG_UPDATE_API_DOCS"):
        OPENAPI_FILE.write_text(json.dumps(served, indent=2) + "\n", encoding="utf-8", newline="\n")
        for f in GENERATED_DOCS:
            f.write_text(service.splice_reference(f.read_text(encoding="utf-8")), encoding="utf-8", newline="\n")
    committed = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))
    assert served == committed, "the API changed: run WORKGANG_UPDATE_API_DOCS=1 pytest tests/test_server.py " \
                                "-k api_schema, and check the change against docs/api.md's policy"
    for f in GENERATED_DOCS:
        text = f.read_text(encoding="utf-8")
        assert service.splice_reference(text) == text, f"{f.name} is out of date (WORKGANG_UPDATE_API_DOCS=1)"
        for o in service.OPERATIONS:
            assert f"`{o.method} /api/v1{o.path}`" in text, (f.name, o.name)


def test_api_schema_covers_every_operation_with_documented_errors():
    from workgang import service
    from workgang.service import OPERATIONS, ServiceError
    doc = service.openapi()
    assert doc["openapi"].startswith("3.1") and doc["info"]["version"] == str(service.API_VERSION)
    ops = {e["operationId"]: (path, m, e) for path, item in doc["paths"].items() for m, e in item.items()}
    assert set(ops) == {o.name for o in OPERATIONS}
    for o in OPERATIONS:
        path, method, e = ops[o.name]
        assert (path, method) == ("/api/v1" + o.path, o.method.lower())
        assert {"400", "401", "403", "500"} <= set(e["responses"]), o.name
        assert str(o.status) in e["responses"]
        if o.path_params:
            assert "404" in e["responses"] and {p["name"] for p in e["parameters"] if p["in"] == "path"} == \
                set(o.path_params)
        if o.method != "GET" and set(o.props) - set(o.path_params):
            body = e["requestBody"]["content"]["application/json"]["schema"]
            assert body["additionalProperties"] is False and set(body.get("required", [])) <= set(o.required)
        assert e["x-workgang"]["needs_control_key"] is (o.method != "GET")
        for ref in e["responses"].values():
            if "$ref" in ref:
                assert ref["$ref"].rsplit("/", 1)[1] in doc["components"]["responses"]
    # every error code is in the schema and in docs/api.md's table, with its status
    assert set(service.ERROR_CODES) == set(ServiceError.STATUS)
    api_md = (ROOT / "docs" / "api.md").read_text(encoding="utf-8")
    for code, status in ServiceError.STATUS.items():
        assert f"| `{code}` | {status} | {ServiceError.EXIT[code]} |" in api_md, code
        assert code in doc["components"]["schemas"]["Error"]["properties"]["error"]["properties"]["code"][
            "description"]
    for word in ("Deprecation: true", "/api/v2", "Additive changes", "Breaking changes"):
        assert word in api_md
    nav = (ROOT / "zensical.toml").read_text(encoding="utf-8")
    assert '"api.md"' in nav


def test_api_schema_is_valid_openapi():
    validator = pytest.importorskip("openapi_spec_validator")
    from workgang.service import openapi
    validator.validate(openapi())


def test_legacy_aliases_are_routes_and_say_they_are_deprecated(engine):
    from workgang.service import LEGACY_ALIASES, op
    app = create_app(engine, start_engine=False)
    routes = {(m, r.path) for r in app.routes if getattr(r, "methods", None) for m in r.methods}
    for name, aliases in LEGACY_ALIASES.items():
        op(name)
        for alias in aliases:
            method, path = alias.split(" ", 1)
            assert (method, path) in routes, alias
    with TestClient(app, base_url=LOCAL) as c:
        for alias in sorted({a for v in LEGACY_ALIASES.values() for a in v if a.startswith("GET ")
                             and "{" not in a}):
            r = c.get(alias.split(" ", 1)[1])
            assert r.status_code < 500 and r.headers.get("deprecation") == "true", alias
        assert "deprecation" not in c.get("/api/v1/status").headers


# ---- H5 (T121): no way around the control key from what a restricted session can read ---------------------------
def _serve(repo, monkeypatch, capsys, **extra):
    """`workgang serve` up to uvicorn: the app it would run, and what it printed."""
    import argparse

    import uvicorn

    from workgang import cli
    got = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: got.update(app=app))
    cli.cmd_serve(argparse.Namespace(repo=str(repo), host="", port=8765, token="", open=False, fake=True,
                                     lan=False, **extra))
    return got.get("app"), capsys.readouterr().out


def test_serve_refuses_a_token_on_the_command_line_or_in_the_committed_config(engine, monkeypatch, capsys):
    import argparse

    from workgang import cli
    with pytest.raises(SystemExit, match="--token` is no longer accepted.*WORKGANG_TOKEN"):
        cli.cmd_serve(argparse.Namespace(repo=str(engine.repo), host="", port=8765, token="tok", open=False,
                                         fake=True, lan=False))
    cfg = engine.repo / ".workgang" / "config.toml"
    cfg.write_text(cfg.read_text() + '[server]\ntoken = "tok-committed"\n', encoding="utf-8", newline="\n")
    with pytest.raises(SystemExit, match="committed"):
        _serve(engine.repo, monkeypatch, capsys)


def test_serve_prints_a_launch_link_not_the_key(engine, monkeypatch, capsys):
    import re
    app, out = _serve(engine.repo, monkeypatch, capsys)
    url = re.search(r"http://127\.0\.0\.1:8765/\S*", out).group(0)
    assert "?launch=" in url and "token=" not in url
    with TestClient(app, base_url=LOCAL) as browser:
        r = browser.post("/api/session", json={"launch": url.split("launch=")[1]})
        key = r.json()["key"]
        assert key and key not in url
        assert browser.put("/api/settings", json={"mode": "paused"}, headers={"x-workgang-token": key}).status_code == 200


@pytest.mark.parametrize("token_from", ["none", "env", "hashed-file"])
def test_a_restricted_sessions_readable_paths_and_environment_hold_no_usable_key_or_cookie(
        engine, monkeypatch, capsys, tmp_path, token_from):
    """The acceptance test for H5. Serve, sign a browser in the way the printed link does, and leave behind what a
    browser keeps on disk (its cookie store and its history). Then, as a restricted session that may read anywhere:
    the control key and the server token appear in no readable file and in no session's environment, and every
    secret-looking thing it can find (the browser's cookie, the used link, the token file, its environment) is
    refused when it tries to change something."""
    import os
    import re

    from workgang import profiles, webauth
    from workgang.runner.claude import session_env

    home = tmp_path / "home"
    profile_dir = home / ".mozilla" / "firefox" / "default"
    profile_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    token_path = webauth.token_file()
    token = "tok-" + os.urandom(8).hex()
    if token_from == "env":
        monkeypatch.setenv("WORKGANG_TOKEN", token)
    elif token_from == "hashed-file":
        token_path.write_text(webauth.token_hash(token), encoding="utf-8", newline="\n")
    cfg = engine.repo / ".workgang" / "config.toml"
    cfg.write_text(cfg.read_text() + '[security]\nprofile = "restricted"\n', encoding="utf-8", newline="\n")

    app, out = _serve(engine.repo, monkeypatch, capsys)
    link = re.search(r"http://127\.0\.0\.1:8765/\S*", out).group(0)
    with TestClient(app, base_url=LOCAL) as browser:
        r = browser.post("/api/session", json={"launch": link.split("launch=")[1]})
        assert r.status_code == 200
        key = r.json()["key"]
        cookie = browser.cookies.get(webauth.COOKIE)
        assert key and cookie
        # what the browser leaves on disk: plaintext, as Firefox's cookies.sqlite and places.sqlite effectively are
        (profile_dir / "cookies.sqlite").write_text(f"127.0.0.1\tFALSE\t/\tFALSE\t0\t{webauth.COOKIE}\t{cookie}\n",
                                                   encoding="utf-8", newline="\n")
        (profile_dir / "places.sqlite").write_text(f"{link}\nhttp://127.0.0.1:8765/#/inbox\n", encoding="utf-8",
                                                  newline="\n")
        assert browser.put("/api/settings", json={"mode": "paused"}, headers={"x-workgang-token": key}).status_code \
            == 200

        # ---- the session's view ----
        spec = type("Spec", (), {"security": {"name": "restricted"}, "cwd": engine.repo})()
        assert profiles.of(spec).restricted
        env_restricted = profiles.filtered_env(profiles.of(spec), profiles.claude_env_names(engine.config))
        env_sdk = {**os.environ, **session_env(engine.config, spec)}       # what the SDK hands Claude Code
        for env in (env_restricted, env_sdk, dict(os.environ)):            # dict(os.environ): even trusted-local
            assert "WORKGANG_TOKEN" not in {k for k, v in env.items() if v}
            for value in env.values():
                assert key not in value and token not in value

        readable = [engine.repo, tmp_path / "wt", home, token_path.parent]
        blobs = {p: p.read_bytes() for root in readable if root.exists() for p in root.rglob("*") if p.is_file()}
        assert any(p.name == "state.db" for p in blobs)                    # the session store was looked at
        for p, data in blobs.items():
            assert key.encode() not in data, p
            assert token.encode() not in data, p

        found = set(re.findall(rb"[A-Za-z0-9_\-:]{20,}", b"\n".join(blobs.values())))
        found |= {v.encode() for v in env_sdk.values() if len(v) >= 20}
        found.add(link.encode())
        stolen_cookie = re.search(rf"{webauth.COOKIE}\t(\S+)".encode(), (profile_dir / "cookies.sqlite").read_bytes())
        assert stolen_cookie.group(1).decode() == cookie
        with TestClient(app, base_url=LOCAL, cookies={webauth.COOKIE: cookie}) as session:
            if token_from == "none":
                assert session.get("/api/state").status_code == 200       # the copied cookie still reads...
            r = session.put("/api/settings", json={"mode": "attended"})
            assert r.status_code == 401                                   # ...but can't change anything
            launch = link.split("launch=")[1]
            assert session.post("/api/session", json={"launch": launch}).status_code == 401    # spent
            for candidate in sorted(found):
                value = candidate.decode(errors="replace")
                if not value.isascii():
                    continue
                r = session.put("/api/settings", json={"mode": "attended"}, headers={"x-workgang-token": value})
                assert r.status_code == 401, value
            with pytest.raises(Exception):
                with session.websocket_connect("ws://127.0.0.1:8765/ws/term/T1") as ws:
                    ws.receive_text()


def test_cost_figures_are_labelled_by_source_over_http(engine):
    """T44: the board (/api/state), task page and commit ledger carry a source label beside every cost."""
    g = engine.create_goal("G", "", auto_plan=False)
    p = engine.create_plan(g.id, "P", "", with_planner=False)
    t = engine.create_task(p.id, "Local", "external", "")
    rid = engine.store.start_run(t.id, None, "attended", "task", None)
    engine.store.end_run(rid, result="completed", cost_source="local", cost_usd=0.0)
    engine.store.add_commit({"sha": "c" * 40, "task_id": t.id, "kind": "task", "subject": "z"})
    app = create_app(engine, start_engine=False)
    with TestClient(app, base_url=LOCAL) as c:
        state = c.get("/api/state").json()
        (row,) = [x for x in state["tasks"] if x["id"] == t.id]
        assert row["cost_source"] == "local" and row["cost_sources"] == {"local": 0.0}
        assert state["spend_total_label"]["cost_source"] == "local"
        assert c.get(f"/api/tasks/{t.id}").json()["task"]["cost_source"] == "local"
        assert c.get(f"/api/v1/tasks/{t.id}").json()["task"]["cost_source"] == "local"
        (merge,) = [e for e in c.get("/api/ledger/commits").json() if e["type"] == "merge"]
        assert merge["cost_source"] == "local" and merge["unavailable_runs"] == 0
        summary = c.get("/api/ledger/costs").json()
        assert summary["total_source"] == "local" and summary["today_unavailable_runs"] == 0
