"""T109: a safe LAN mode for the same WiFi."""
import argparse

import pytest

from workgang import cli, lan
from workgang.config import Config
from workgang.doctor import firewall_hint, phone_checks

httpx = pytest.importorskip("httpx")
from starlette.testclient import TestClient  # noqa: E402

from workgang.server import create_app  # noqa: E402

LAN = "http://192.168.1.20:8765"


@pytest.mark.parametrize("addr,private", [("192.168.1.5", True), ("10.1.2.3", True), ("172.20.0.1", True),
                                          ("169.254.10.1", True), ("fd12:3456::1", True), ("fe80::1", True),
                                          ("127.0.0.1", False), ("100.101.102.103", False), ("8.8.8.8", False),
                                          ("2001:4860::8888", False), ("0.0.0.0", False), ("nope", False)])
def test_is_private(addr, private):
    assert lan.is_private(addr) is private


@pytest.mark.parametrize("client,allowed,ok", [
    ("127.0.0.1", [], True), ("::1", [], True), ("192.168.1.50", [], True), ("10.0.0.9", [], True),
    ("100.90.1.2", [], True),                      # Tailscale
    ("fd7a:115c:a1e0::5", [], True), ("fd00::5", [], True),
    ("203.0.113.9", [], False), ("2001:db8::9", [], False),
    ("192.168.1.50", ["192.168.1.0/24"], True), ("192.168.2.50", ["192.168.1.0/24"], False),
    ("127.0.0.1", ["192.168.1.0/24"], True),       # loopback always
    ("::ffff:192.168.1.50", ["192.168.1.0/24"], True),
    ("fd00::5", ["192.168.1.0/24", "fd00::/64"], True),
])
def test_client_check(client, allowed, ok):
    assert (lan.client_problem(client, lan.parse_clients(allowed)) == "") is ok


def test_bad_allowed_clients_entry():
    with pytest.raises(ValueError, match="not an IP address or CIDR"):
        lan.parse_clients(["192.168.1.0/24", "my-phone"])


def test_guard_refuses_clients_outside_the_network(engine):
    app = create_app(engine, start_engine=False, host="192.168.1.20", port=8765)
    with TestClient(app, base_url=LAN, client=("192.168.1.50", 5000)) as phone:
        assert phone.get("/api/state").status_code != 403
    with TestClient(app, base_url=LAN, client=("203.0.113.9", 5000)) as stranger:
        r = stranger.get("/api/state")
        assert r.status_code == 403 and "outside the local network" in r.json()["error"]
        assert stranger.get("/").status_code == 403


def test_guard_uses_allowed_clients(engine):
    engine.config.data["server"]["allowed_clients"] = ["192.168.1.0/24"]
    app = create_app(engine, start_engine=False, host="192.168.1.20", port=8765)
    with TestClient(app, base_url=LAN, client=("192.168.7.50", 5000)) as other:
        r = other.get("/api/state")
        assert r.status_code == 403 and "server.allowed_clients" in r.json()["error"]


def test_loopback_bind_checks_no_clients(engine):
    app = create_app(engine, start_engine=False, port=8765)
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("203.0.113.9", 5000)) as c:
        assert c.get("/api/state").status_code == 200


def test_lan_host_picks_the_default_route_address(monkeypatch, capsys):
    monkeypatch.setattr(lan, "primary_address", lambda: "192.168.1.20")
    monkeypatch.setattr(lan, "candidate_addresses", lambda: ["192.168.1.20", "10.8.0.2"])
    assert cli._lan_host("") == "192.168.1.20"
    assert "10.8.0.2" in capsys.readouterr().out
    assert cli._lan_host("10.8.0.2") == "10.8.0.2"


@pytest.mark.parametrize("requested,message", [("0.0.0.0", "not every interface"), ("8.8.8.8", "private address"),
                                               ("127.0.0.1", "private address"),
                                               ("100.101.102.103", "Tailscale address")])
def test_lan_host_refuses_public_loopback_and_all_interfaces(monkeypatch, requested, message):
    monkeypatch.setattr(lan, "primary_address", lambda: "192.168.1.20")
    monkeypatch.setattr(lan, "candidate_addresses", lambda: ["192.168.1.20"])
    with pytest.raises(SystemExit) as e:
        cli._lan_host(requested)
    assert message in str(e.value)


def test_lan_host_refuses_when_only_public_address(monkeypatch):
    monkeypatch.setattr(lan, "primary_address", lambda: "203.0.113.5")
    monkeypatch.setattr(lan, "candidate_addresses", lambda: [])
    with pytest.raises(SystemExit, match="none found"):
        cli._lan_host("")


def test_serve_lan_binds_to_the_private_address_and_prints_pairing(engine, monkeypatch, capsys):
    monkeypatch.setattr(lan, "primary_address", lambda: "192.168.1.20")
    monkeypatch.setattr(lan, "candidate_addresses", lambda: ["192.168.1.20"])
    ran = {}
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda app, host, port, log_level: ran.update(host=host, port=port))
    cli.cmd_serve(argparse.Namespace(repo=str(engine.repo), host="", port=8799, token="", open=False, fake=True,
                                     lan=True))
    out = capsys.readouterr().out
    assert ran == {"host": "192.168.1.20", "port": 8799}
    assert "http://192.168.1.20:8799/pair?code=" in out and "plain HTTP" in out and "never on public" in out


def test_doctor_phone_checks(tmp_path, monkeypatch):
    monkeypatch.delenv("WORKGANG_CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(lan, "primary_address", lambda: "192.168.1.20")
    cfg = Config.load(tmp_path)
    cfg.data["server"]["allowed_hosts"] = ["*"]
    checks = {c.name: c for c in phone_checks(cfg, platform="win32")}
    assert checks["Allowed hosts"].status == "warn"
    assert "New-NetFirewallRule" in checks["Phone on the same WiFi"].detail
    assert "http://192.168.1.20:8765" in checks["Phone on the same WiFi"].detail
    cfg.data["server"]["allowed_clients"] = ["phone"]
    assert {c.name: c for c in phone_checks(cfg)}["Allowed clients"].status == "fail"


def test_firewall_hints_per_platform():
    assert "Private" in firewall_hint(8765, "win32")
    assert "System Settings" in firewall_hint(8765, "darwin")
    assert "ufw" in firewall_hint(8765, "linux")
