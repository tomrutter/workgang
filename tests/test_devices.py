"""T108: signed-in devices, who approved what, and the actions kept on the desktop."""
import pytest

httpx = pytest.importorskip("httpx")
from starlette.testclient import TestClient  # noqa: E402

from workgang import timeline  # noqa: E402
from workgang.server import create_app  # noqa: E402
from workgang.webauth import COOKIE, WebAuth  # noqa: E402

LOCAL = "http://127.0.0.1:8765"
LAN = "http://192.168.1.20:8765"
PHONE = ("192.168.1.50", 50123)
UA = "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36"


@pytest.fixture
def setup(engine, tmp_path):
    wa = WebAuth(tmp_path / "sessions.db")
    secret, sess = wa.create_session("paired", PHONE[0], UA)
    app = create_app(engine, token="s3cret", start_engine=False, host="192.168.1.20", port=8765, webauth=wa)
    phone = TestClient(app, base_url=LAN, client=PHONE, cookies={COOKIE: secret})
    desk = TestClient(app, base_url=LOCAL, headers={"x-workgang-token": "s3cret"})
    with phone, desk:
        yield engine, wa, sess, phone, desk


def external_item(engine):
    g = engine.create_goal("G", "", auto_plan=False)
    p = engine.create_plan(g.id, "P", "", with_planner=False)
    t = engine.create_task(p.id, "Receive data", "external", "Waiting.")
    engine.refresh()
    (item,) = engine.store.inbox()
    return t, item


def test_devices_list_and_revoke_from_settings(setup):
    engine, wa, sess, phone, desk = setup
    d = desk.get("/api/devices").json()
    assert d["desktop"] is True and [x["name"] for x in d["devices"]] == ["Android phone (Chrome)"]
    assert desk.post(f"/api/devices/{sess.id}/rename", json={"name": "Tom's Pixel"}).json()["ok"]
    assert wa.get(sess.id).name == "Tom's Pixel"
    assert desk.post("/api/devices/revoke_others", json={}).json()["revoked"] == 1
    assert phone.get("/api/state").status_code == 401
    assert desk.get("/api/devices").json()["devices"] == []


def test_answer_records_the_device_and_shows_on_the_timeline(setup):
    engine, wa, sess, phone, desk = setup
    t, item = external_item(engine)
    assert phone.post(f"/api/inbox/{item.id}/respond", json={"note": "data/x.csv"}).json()["ok"]
    answered = engine.store.inbox_item(item.id)
    assert answered.response["by"].endswith("from Android phone (Chrome)")
    assert answered.response["device"] == {"id": sess.id, "name": "Android phone (Chrome)"}
    lines = [timeline.summary(r) for r in timeline.timeline(engine.store, t.id)]
    assert f"answered external #{item.id} from Android phone (Chrome)" in lines


def test_desktop_answers_are_not_stamped(setup):
    engine, wa, sess, phone, desk = setup
    _, item = external_item(engine)
    assert desk.post(f"/api/inbox/{item.id}/respond", json={"note": "here"}).json()["ok"]
    assert "device" not in (engine.store.inbox_item(item.id).response or {})


@pytest.mark.parametrize("method,path,body", [
    ("put", "/api/caps", {"mode": "unattended", "max_usd": 100}),
    ("post", "/api/caps/reset", {"mode": "unattended"}),
    ("post", "/api/rollback", {"task_id": "T1"}),
    ("put", "/api/settings", {"max_parallel": 12}),
    ("post", "/api/tasks/T1/takeover_end", {"action": "resume"}),
    ("post", "/api/pairing", {}),
])
def test_desktop_only_actions_refused_from_a_phone(setup, method, path, body):
    engine, wa, sess, phone, desk = setup
    r = getattr(phone, method)(path, json=body)
    assert r.status_code == 403 and "computer running Workgang" in r.json()["error"], r.text


def test_phone_can_pause_and_desktop_can_change_caps(setup):
    engine, wa, sess, phone, desk = setup
    assert phone.put("/api/settings", json={"mode": "paused"}).json()["mode"] == "paused"
    assert desk.put("/api/caps", json={"mode": "unattended", "max_usd": 3}).status_code == 200


def test_project_wide_grant_refused_from_a_phone_task_grant_allowed(setup):
    engine, wa, sess, phone, desk = setup
    g = engine.create_goal("G", "", auto_plan=False)
    p = engine.create_plan(g.id, "P", "", with_planner=False)
    t = engine.create_task(p.id, "B", "build", "fake: permission npm run lint")
    item = engine.store.add_inbox(t.id, "permission", {"command": "npm run lint", "describe": "Bash(npm run lint)",
                                                       "suggest": "Bash(npm run *)", "tool": "Bash",
                                                       "input": {"command": "npm run lint"}})
    for scope in ("project", "plan"):
        r = phone.post(f"/api/inbox/{item.id}/respond", json={"decision": "always", "pattern": "Bash(npm run *)",
                                                              "scope": scope})
        assert r.status_code == 403 and "beyond this task" in r.json()["error"]
    assert engine.store.inbox_item(item.id).open
    # "always" with no scope is a task grant (T122), so a phone may give it
    r = phone.post(f"/api/inbox/{item.id}/respond", json={"decision": "always", "pattern": "Bash(npm run *)"})
    assert r.status_code == 200, r.text
    (g,) = engine.store.grants()
    assert g.scope == "task" and g.scope_ref == t.id


def test_new_device_notifies(engine, tmp_path):
    engine.config.data["notify"].update(webhook_url="https://ntfy.example/t")
    engine.notifier.synchronous = True
    engine.notifier._send = lambda msg: None
    wa = WebAuth(tmp_path / "s.db")
    create_app(engine, token="s3cret", start_engine=False, webauth=wa)
    wa.redeem(wa.new_pairing().code, "192.168.1.77", UA)
    msg = engine.notifier.sent[-1]
    assert msg["kind"] == "device" and "Android phone" in msg["head"] and "192.168.1.77" in msg["detail"]
