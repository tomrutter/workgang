import pytest

httpx = pytest.importorskip("httpx")
from starlette.testclient import TestClient  # noqa: E402

from workgang.server import create_app  # noqa: E402


def test_api_roundtrip(engine):
    app = create_app(engine, start_engine=False)
    with TestClient(app) as c:
        g = c.post("/api/goals", json={"title": "G", "auto_plan": False}).json()
        p = c.post("/api/plans", json={"goal_id": g["id"], "title": "P", "with_planner": False}).json()
        t = c.post("/api/tasks", json={"plan_id": p["id"], "title": "T", "kind": "external"}).json()
        engine.refresh()
        state = c.get("/api/state").json()
        assert state["tasks"][0]["status"] == "waiting_external"
        (item,) = c.get("/api/inbox").json()
        assert c.post(f"/api/inbox/{item['id']}/respond", json={"note": "here"}).json() == {"ok": True}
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
    with TestClient(app) as c:
        assert c.get("/api/state").status_code == 401
        assert c.get("/api/state", headers={"x-workgang-token": "s3cret"}).status_code == 200
