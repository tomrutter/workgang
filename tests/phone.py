"""Helpers for the phone-layout tests (T104, T105): a live server on a free port and a phone-sized browser.

Skipped unless the Python ``playwright`` package and a Chromium build are available and the frontend is built.
Set ``WORKGANG_CHROMIUM`` to a Chromium executable when Playwright's own download isn't installed.
"""
from __future__ import annotations

import contextlib
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import pytest

STATIC_INDEX = Path(__file__).resolve().parents[1] / "src" / "workgang" / "static" / "index.html"
PHONES = {"small": (360, 740), "iphone": (390, 844)}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def live_server(engine: Any) -> Iterator[str]:
    """Serve ``engine`` with uvicorn on a free loopback port, in a thread; yields the base URL."""
    uvicorn = pytest.importorskip("uvicorn")
    from workgang.server import create_app

    if not STATIC_INDEX.exists() or "/assets/" not in STATIC_INDEX.read_text(encoding="utf-8", errors="replace"):
        pytest.skip("frontend not built (python scripts/build_frontend.py)")
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(engine, start_engine=False, port=port), host="127.0.0.1",
                                           port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started:
        if time.time() > deadline:
            pytest.fail("test server did not start")
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@contextlib.contextmanager
def phone_page(width: int, height: int) -> Iterator[Any]:
    """A touch-screen page at width × height (CSS pixels)."""
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        browser = None
        for exe in (None, os.environ.get("WORKGANG_CHROMIUM"), "/opt/pw-browsers/chromium"):
            if exe is not None and not Path(exe).exists():
                continue
            try:
                browser = p.chromium.launch(**({"executable_path": exe} if exe else {}))
                break
            except sync_api.Error:
                continue
        if browser is None:
            pytest.skip("no Chromium for Playwright (set WORKGANG_CHROMIUM)")
        try:
            page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=True, has_touch=True)
            yield page
        finally:
            browser.close()


OVERFLOW_JS = """(vw) => {
  const out = [];
  for (const el of document.querySelectorAll('body *')) {
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.right <= vw + 1) continue;
    let a = el.parentElement, clipped = false;
    while (a) {   // inside a box that scrolls or clips within the viewport: fine
      const s = getComputedStyle(a);
      if (['auto', 'scroll', 'hidden'].includes(s.overflowX) && a.getBoundingClientRect().right <= vw + 1) { clipped = true; break; }
      a = a.parentElement;
    }
    if (!clipped) out.push(el.tagName.toLowerCase() + '.' + String(el.className).slice(0, 40) + ' right=' + Math.round(r.right));
  }
  return {scrollWidth: document.documentElement.scrollWidth, wide: out.slice(0, 10)};
}"""


def overflow(page: Any, width: int) -> dict[str, Any]:
    """Elements wider than the viewport that don't sit inside a scrolling box."""
    return page.evaluate(OVERFLOW_JS, width)


def open_route(page: Any, base: str, route: str) -> None:
    page.goto(f"{base}/#/{route}")
    page.wait_for_selector(".app", timeout=15000)
    page.wait_for_load_state("networkidle")
