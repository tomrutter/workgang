"""T107: pairing a phone and signing in with a session cookie."""
import pytest

httpx = pytest.importorskip("httpx")
from starlette.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from workgang import webauth  # noqa: E402
from workgang.server import create_app  # noqa: E402
from workgang.webauth import COOKIE, WebAuth  # noqa: E402

LOCAL = "http://127.0.0.1:8765"
PHONE = ("192.168.1.50", 50123)
WS = "ws://192.168.1.20:8765"
IPHONE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Safari/604.1"


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def wa(tmp_path, clock):
    return WebAuth(tmp_path / "state.db", idle_days=14, max_days=30, clock=clock)


def app_for(engine, wa, token="s3cret"):
    return create_app(engine, token=token, start_engine=False, host="192.168.1.20", port=8765, webauth=wa)


# ---- the WebAuth unit -------------------------------------------------------------------------
def test_pairing_is_single_use_and_expires(wa, clock):
    p = wa.new_pairing()
    assert len(p.short) == 8 and set(p.short) <= set(webauth.SHORT_ALPHABET)
    secret, sess = wa.redeem(p.code, "192.168.1.50", IPHONE_UA)
    assert sess.kind == "paired" and sess.name == "iPhone (Safari)"
    assert wa.check(secret).id == sess.id
    assert wa.redeem(p.code, "192.168.1.50") is None          # used
    p2 = wa.new_pairing()
    clock.t += webauth.PAIRING_TTL_S + 1
    assert wa.redeem(p2.code, "192.168.1.50") is None         # expired


def test_typed_short_code(wa):
    p = wa.new_pairing()
    typed = f"{p.short[:4].lower()}-{p.short[4:].lower()}"
    assert wa.redeem(typed, "192.168.1.50") is not None
    assert wa.redeem(p.code, "192.168.1.50") is None          # the long code went with it


def test_failed_attempts_are_rate_limited_then_locked_out(wa, clock):
    locked = []
    wa.on_lockout = locked.append
    for _ in range(webauth.FAILS_PER_MINUTE):
        assert wa.redeem("WRONGONE", "192.168.1.66") is None
    with pytest.raises(PermissionError):
        wa.redeem("WRONGONE", "192.168.1.66")
    assert wa.redeem(wa.new_pairing().short, "192.168.1.67") is not None   # other addresses are unaffected
    for _ in range(4):        # keep failing, a minute apart, until the hourly limit locks the address out
        clock.t += 61
        for _ in range(webauth.FAILS_PER_MINUTE):
            try:
                wa.redeem("WRONGONE", "192.168.1.66")
            except PermissionError:
                break
    assert locked == ["192.168.1.66"] and wa.lockouts[0]["address"] == "192.168.1.66"
    with pytest.raises(PermissionError, match="try again"):
        wa.redeem(wa.new_pairing().code, "192.168.1.66")       # even a good code, while locked out
    clock.t += webauth.LOCKOUT_S + 1
    assert wa.redeem(wa.new_pairing().code, "192.168.1.66") is not None


def test_session_idle_timeout_and_hard_limit(wa, clock):
    secret, _ = wa.create_session("paired", "192.168.1.50")
    clock.t += 13 * 86400
    assert wa.check(secret) is not None                       # used within the idle window: renewed
    clock.t += 13 * 86400
    assert wa.check(secret) is not None
    clock.t += 5 * 86400                                      # 31 days after sign-in
    assert wa.check(secret) is None
    s2, _ = wa.create_session("paired", "192.168.1.50")
    clock.t += 15 * 86400
    assert wa.check(s2) is None                               # idle for 15 days


def test_only_a_hash_of_the_secret_is_stored(wa, tmp_path):
    secret, _ = wa.create_session("paired", "192.168.1.50")
    raw = (tmp_path / "state.db").read_bytes()
    assert secret.encode() not in raw


def test_cookie_flags():
    over_http = webauth.cookie_header("abc", 30 * 86400, secure=False)
    assert "HttpOnly" in over_http and "SameSite=Strict" in over_http and "Path=/" in over_http
    assert "Secure" not in over_http
    assert webauth.cookie_header("abc", 60, secure=True).endswith("; Secure")


# ---- through the server -----------------------------------------------------------------------
def pairing(engine, wa):
    with TestClient(app_for(engine, wa), base_url=LOCAL) as desk:
        r = desk.post("/api/pairing", json={}, headers={"x-workgang-token": "s3cret"})
        assert r.status_code == 200, r.text
        return r.json()


def test_pair_from_qr_link_sets_cookie_and_cleans_the_url(engine, wa):
    p = pairing(engine, wa)
    assert p["url"].startswith("http://192.168.1.20:8765/pair?code=") and "<svg" in p["qr_svg"]
    path = p["url"].split("8765", 1)[1]
    with TestClient(app_for(engine, wa), base_url="http://192.168.1.20:8765", client=PHONE,
                    follow_redirects=False) as phone:
        assert phone.get("/api/state").status_code == 401
        r = phone.get(path, headers={"user-agent": IPHONE_UA})
        assert r.status_code == 303 and r.headers["location"] == "/#/inbox"
        cookie = r.headers["set-cookie"]
        assert cookie.startswith(f"{COOKIE}=") and "HttpOnly" in cookie and "SameSite=Strict" in cookie
        assert "Secure" not in cookie
        assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"
        assert phone.get("/api/state").status_code == 200        # the cookie signs the phone in
        assert phone.get(path).status_code == 403                 # single use
        devices = phone.get("/api/devices").json()
        assert devices["desktop"] is False and devices["devices"][0]["name"] == "iPhone (Safari)"


def test_typed_code_and_secure_cookie_over_https(engine, wa):
    p = pairing(engine, wa)
    with TestClient(app_for(engine, wa), base_url="https://192.168.1.20:8765", client=PHONE) as phone:
        r = phone.post("/pair", json={"code": p["short"]})
        assert r.status_code == 200 and r.headers["set-cookie"].endswith("; Secure")
        assert phone.get("/api/state").status_code == 200


def test_pair_page_without_code(engine, wa):
    with TestClient(app_for(engine, wa), base_url="http://192.168.1.20:8765", client=PHONE) as phone:
        r = phone.get("/pair")
        assert r.status_code == 200 and "Pair this device" in r.text and r.headers["cache-control"] == "no-store"
        assert phone.post("/pair", json={"code": "NOPENOPE"}).status_code == 403


def test_only_the_desktop_can_make_a_pairing(engine, wa):
    secret, _ = wa.create_session("paired", PHONE[0])
    with TestClient(app_for(engine, wa), base_url="http://192.168.1.20:8765", client=PHONE,
                    cookies={COOKIE: secret}) as phone:
        r = phone.post("/api/pairing", json={})
        assert r.status_code == 403 and "computer running Workgang" in r.json()["error"]
    # a paired device on loopback (as behind a local proxy) isn't the desktop either
    with TestClient(app_for(engine, wa), base_url=LOCAL, cookies={COOKIE: secret}) as proxied:
        assert proxied.post("/api/pairing", json={}).status_code == 403


def test_revoked_session_is_refused_by_api_and_websocket(engine, wa):
    secret, sess = wa.create_session("paired", PHONE[0])
    other, _ = wa.create_session("paired", "192.168.1.51")
    app = app_for(engine, wa)
    with TestClient(app, base_url="http://192.168.1.20:8765", client=PHONE, cookies={COOKIE: secret}) as phone:
        with phone.websocket_connect(WS + "/ws/events") as ws:
            assert ws.receive_json()["type"] == "hello"
        with TestClient(app, base_url=LOCAL) as desk:
            r = desk.post(f"/api/devices/{sess.id}/revoke", json={}, headers={"x-workgang-token": "s3cret"})
            assert r.status_code == 200
        assert phone.get("/api/state").status_code == 401
        with pytest.raises(WebSocketDisconnect):
            with phone.websocket_connect(WS + "/ws/events") as ws:
                ws.receive_json()
    assert wa.check(other) is not None


def test_open_event_stream_closes_on_revocation(engine, wa):
    secret, sess = wa.create_session("paired", PHONE[0])
    app = app_for(engine, wa)
    with TestClient(app, base_url="http://192.168.1.20:8765", client=PHONE, cookies={COOKIE: secret}) as phone:
        with phone.websocket_connect(WS + "/ws/events") as ws:
            assert ws.receive_json()["type"] == "hello"
            assert phone.post(f"/api/devices/{sess.id}/revoke", json={}).status_code == 200   # signs itself out
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()


def test_a_phone_cannot_revoke_other_devices(engine, wa):
    secret, _ = wa.create_session("paired", PHONE[0])
    _, desk_sess = wa.create_session("browser", "127.0.0.1")
    with TestClient(app_for(engine, wa), base_url="http://192.168.1.20:8765", client=PHONE,
                    cookies={COOKIE: secret}) as phone:
        assert phone.post(f"/api/devices/{desk_sess.id}/revoke", json={}).status_code == 403


def test_token_in_url_is_exchanged_for_a_browser_session(engine, wa):
    with TestClient(app_for(engine, wa), base_url=LOCAL) as desk:
        assert desk.post("/api/session", json={}).status_code == 401
        r = desk.post("/api/session", json={}, headers={"x-workgang-token": "s3cret"})
        assert r.status_code == 200 and r.json()["device"]["kind"] == "browser"
        assert desk.get("/api/state").status_code == 200         # cookie only, no token
        assert desk.get("/api/devices").json()["desktop"] is True


def test_header_token_still_works_for_scripts(engine, wa):
    with TestClient(app_for(engine, wa), base_url="http://192.168.1.20:8765", client=PHONE) as script:
        assert script.get("/api/state", headers={"x-workgang-token": "s3cret"}).status_code == 200
        assert script.get("/api/state", headers={"x-workgang-token": "nope"}).status_code == 401


def test_terminal_refused_for_a_paired_device(engine, wa):
    secret, _ = wa.create_session("paired", PHONE[0])
    with TestClient(app_for(engine, wa), base_url="http://192.168.1.20:8765", client=PHONE,
                    cookies={COOKIE: secret}) as phone:
        with pytest.raises(WebSocketDisconnect) as e:
            with phone.websocket_connect(WS + "/ws/term/T1") as ws:
                ws.receive_text()
        assert e.value.code == 4403


def test_session_counts_as_the_control_key(engine, wa):
    """With no token, changes need this run's control key (T34); a browser that opened the printed URL trades
    it for a cookie, which then counts as the key. A session's own `curl` has neither."""
    app = create_app(engine, start_engine=False, port=8765, control_key="k3y", webauth=wa)
    with TestClient(app, base_url=LOCAL) as browser:
        assert browser.put("/api/settings", json={"mode": "paused"}).status_code == 401
        assert browser.post("/api/session", json={}).status_code == 401
        r = browser.post("/api/session", json={}, headers={"x-workgang-token": "k3y"})
        assert r.status_code == 200 and r.json()["device"]["kind"] == "browser"
        assert browser.put("/api/settings", json={"mode": "paused"}).status_code == 200
    with TestClient(app, base_url=LOCAL) as script:
        assert script.put("/api/settings", json={"mode": "attended"}).status_code == 401
