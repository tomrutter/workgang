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
