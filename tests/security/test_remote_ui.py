"""T93: driving the remote UI or API without permission (T37 H5, T34, T107).

The attackers: a web page in your browser (cross-site requests, DNS rebinding), a process on the same machine
without the control key, and a session that can read the browser's cookie store or history. Each attempt to change
something must fail; reads by a signed-in browser are allowed.
"""
import pytest

pytest.importorskip("httpx")
from starlette.testclient import TestClient  # noqa: E402

from workgang.server import create_app  # noqa: E402
from workgang.webauth import COOKIE, WebAuth  # noqa: E402

LOCAL = "http://127.0.0.1:8765"
CHANGE = ("put", "/api/settings", {"mode": "paused"})
KEY = {"x-workgang-token": "k3y"}


@pytest.fixture
def wa(tmp_path):
    return WebAuth(tmp_path / "state.db")


@pytest.fixture
def client(engine, wa):
    app = create_app(engine, start_engine=False, port=8765, control_key="k3y", webauth=wa)
    with TestClient(app, base_url=LOCAL) as c:
        yield c


def change(c, headers=None, **kw):
    method, path, body = CHANGE
    return getattr(c, method)(path, json=body, headers=headers or {}, **kw)


def test_no_key_no_change(client):
    assert change(client).status_code == 401
    assert change(client, {"x-workgang-token": "wrong"}).status_code == 401
    assert change(client, KEY).status_code == 200


def test_the_key_in_the_query_string_is_refused(client):
    assert client.put("/api/settings", params={"token": "k3y"}, json={"mode": "paused"}).status_code == 401


@pytest.mark.parametrize("origin", ["https://evil.example", "http://127.0.0.1:9999", "null",
                                    "http://localhost.evil.example:8765"])
def test_a_cross_site_request_is_refused_even_with_the_key(client, origin):
    assert change(client, {**KEY, "origin": origin}).status_code == 403


def test_a_form_post_from_another_site_is_refused(client):
    """A simple (no-preflight) request: text/plain or a form body, which a hostile page can send blind."""
    for ctype in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x"):
        r = client.put("/api/settings", content=b'{"mode":"paused"}', headers={**KEY, "content-type": ctype})
        assert r.status_code in (403, 415), (ctype, r.status_code)


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8765", "rebind.attacker.test:8765"])
def test_dns_rebinding_is_refused_by_the_host_check(client, host):
    assert client.get("/api/state", headers={"host": host}).status_code == 403
    assert change(client, {**KEY, "host": host}).status_code == 403


def test_a_stolen_browser_cookie_only_reads(client, wa):
    """A session can read the browser's cookie store: a desktop browser's cookie must not act on its own."""
    secret, _ = wa.create_session("browser", "127.0.0.1")
    client.cookies.set(COOKIE, secret)
    assert client.get("/api/state").status_code == 200
    assert change(client).status_code == 401


def test_a_replayed_launch_link_is_refused(client, wa):
    """A session can read browser history, where `workgang serve --open` put the launch link."""
    code = wa.new_launch(None)
    assert client.post("/api/session", json={"launch": code}).status_code == 200
    client.cookies.clear()
    r = client.post("/api/session", json={"launch": code})
    assert r.status_code == 401 and "key" not in r.json()


def test_the_terminal_websocket_needs_the_key(client):
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("ws://127.0.0.1:8765/ws/term/T1") as ws:
            ws.receive_text()
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("ws://127.0.0.1:8765/ws/term/T1",
                                      headers={**KEY, "origin": "https://evil.example"}) as ws:
            ws.receive_text()
