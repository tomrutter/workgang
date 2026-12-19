"""T104: the web UI at phone widths (Playwright; skipped without a browser or a built frontend)."""
import pytest

from phone import PHONES, live_server, open_route, overflow, phone_page


@pytest.fixture
def sample(engine):
    g = engine.create_goal("Phone goal", "", auto_plan=False)
    p = engine.create_plan(g.id, "Phone plan", "", with_planner=False, scope=["src/**", "docs/**"])
    ext = engine.create_task(p.id, "Receive the sample data from finance, which has a long title to wrap", "external",
                             "Waiting for the sample CSV.")
    engine.create_task(p.id, "Build the thing", "build", "fake: sleep 1", [ext.id],
                       scope=["src/a/really/long/path/that/should/not/overflow/the/screen/**"])
    engine.refresh()
    return engine, ext.id


@pytest.mark.parametrize("phone", sorted(PHONES))
def test_no_horizontal_overflow(sample, phone):
    engine, tid = sample
    w, h = PHONES[phone]
    with live_server(engine) as base, phone_page(w, h) as page:
        for route in ("board", "inbox", f"task/{tid}", "ledger", "settings", "permissions", "more"):
            open_route(page, base, route)
            got = overflow(page, w)
            assert got["scrollWidth"] <= w and not got["wide"], (route, got)


def test_phone_navigation_and_desktop_only(sample):
    engine, tid = sample
    with live_server(engine) as base, phone_page(*PHONES["small"]) as page:
        open_route(page, base, "board")
        assert not page.locator(".sidenav").is_visible()
        nav = page.locator(".phonenav")
        assert nav.is_visible()
        assert [x.split()[0] for x in nav.locator("a").all_inner_texts()] == ["Board", "Inbox", "Ledger", "More"]
        box = nav.locator("a").first.bounding_box()
        assert box and box["height"] >= 44
        nav.get_by_text("More").click()
        page.wait_for_selector(".more")
        assert "Settings" in page.locator(".more").inner_text()
        # terminal take-over is desktop-only: no button or tab, and its URL explains why
        open_route(page, base, f"task/{tid}")
        assert page.get_by_role("button", name="Take over").count() == 0
        assert page.get_by_role("tab", name="Take over").count() == 0
        open_route(page, base, f"task/{tid}/terminal")
        assert "only available on a computer" in page.locator(".desktop-only").inner_text()


def test_desktop_keeps_sidebar_and_take_over(sample):
    engine, tid = sample
    with live_server(engine) as base, phone_page(1280, 800) as page:
        open_route(page, base, f"task/{tid}")
        assert page.locator(".sidenav").is_visible()
        assert not page.locator(".phonenav").is_visible()
        assert page.get_by_role("tab", name="Take over").count() == 1
