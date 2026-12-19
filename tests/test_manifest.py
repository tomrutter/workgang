"""T106: the UI is installable on a phone's home screen (manifest and icons, no service worker)."""
import json
import re
import struct
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
STATIC = Path(__file__).resolve().parents[1] / "src" / "workgang" / "static"


def png_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()[:24]
    assert data[:8] == b"\x89PNG\r\n\x1a\n", path
    return struct.unpack(">II", data[16:24])


def test_manifest_is_valid_and_its_icons_exist():
    manifest = json.loads((FRONTEND / "public" / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert manifest["name"] and manifest["short_name"] and manifest["display"] == "standalone"
    assert manifest["start_url"] == "/#/inbox"
    assert "token" not in manifest["start_url"] and "session" not in manifest["start_url"]
    sizes = set()
    for icon in manifest["icons"]:
        path = FRONTEND / "public" / icon["src"].lstrip("/")
        assert path.is_file(), icon["src"]
        if icon["type"] == "image/png":
            w, h = png_size(path)
            assert icon["sizes"] == f"{w}x{h}", icon["src"]
            sizes.add(w)
    assert {192, 512} <= sizes
    assert any(i.get("purpose") == "maskable" for i in manifest["icons"])


def test_index_links_manifest_and_apple_icon():
    html = (FRONTEND / "index.html").read_text(encoding="utf-8")
    assert '<link rel="manifest" href="/manifest.webmanifest"' in html
    m = re.search(r'<link rel="apple-touch-icon" href="/([^"]+)"', html)
    assert m and png_size(FRONTEND / "public" / m.group(1)) == (180, 180)
    assert 'name="apple-mobile-web-app-capable"' in html and 'name="theme-color"' in html
    assert "serviceWorker" not in html


def test_server_serves_manifest_and_icons(engine):
    pytest.importorskip("httpx")
    if not (STATIC / "manifest.webmanifest").exists():
        pytest.skip("frontend not built (python scripts/build_frontend.py)")
    from starlette.testclient import TestClient

    from workgang.server import create_app

    with TestClient(create_app(engine, token="s3cret", start_engine=False), base_url="http://127.0.0.1:8765") as c:
        # no token needed: the manifest and icons carry no data, and a home-screen launch has no secret in its URL
        r = c.get("/manifest.webmanifest")
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/manifest+json")
        assert r.json()["start_url"] == "/#/inbox"
        assert c.get("/icons/icon-192.png").headers["content-type"] == "image/png"
