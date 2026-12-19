"""T105: opening one inbox item by its link and answering it from a phone."""
import pytest

from phone import PHONES, live_server, open_route, overflow, phone_page

httpx = pytest.importorskip("httpx")
from starlette.testclient import TestClient  # noqa: E402

from workgang.server import create_app  # noqa: E402


@pytest.fixture
def two_items(engine):
    g = engine.create_goal("G", "", auto_plan=False)
    p = engine.create_plan(g.id, "P", "", with_planner=False)
    a = engine.create_task(p.id, "Receive the sample CSV", "external", "Waiting for the sample CSV from finance.")
    b = engine.create_task(p.id, "Receive the logo", "external", "Waiting for the logo.")
    engine.refresh()
    items = {i.task_id: i.id for i in engine.store.inbox()}
    return engine, items[a.id], items[b.id]


def test_inbox_item_by_id(two_items):
    engine, first, _ = two_items
    with TestClient(create_app(engine, start_engine=False), base_url="http://127.0.0.1:8765") as c:
        item = c.get(f"/api/inbox/{first}").json()
        assert item["id"] == first and item["open"] is True and item["task"]["title"] == "Receive the sample CSV"
        assert "triage" in item
        assert c.post(f"/api/inbox/{first}/respond", json={"note": "data/sample.csv"}).json()["ok"] is True
        answered = c.get(f"/api/inbox/{first}").json()
        assert answered["open"] is False          # still served once answered, so an old link says so
        assert c.get("/api/inbox/99999").status_code == 404


def test_open_item_from_link_and_answer_on_a_phone(two_items):
    engine, first, second = two_items
    w, h = PHONES["small"]
    with live_server(engine) as base, phone_page(w, h) as page:
        open_route(page, base, f"inbox/{first}")
        page.wait_for_selector(".inbox-focus .item")
        assert page.locator(".inbox-focus .item").count() == 1
        assert "Receive the sample CSV" in page.locator(".inbox-focus").inner_text()
        assert not overflow(page, w)["wide"]
        button = page.get_by_role("button", name="Mark as received")
        assert button.bounding_box()["height"] >= 44
        page.get_by_label("Where is the data, or what arrived?").fill("data/sample.csv")
        button.click()
        # answering moves on to the next item
        page.wait_for_function(f"location.hash === '#/inbox/{second}'")
        page.wait_for_selector("text=Receive the logo")
        assert engine.store.inbox_item(first).open is False
        # the old link says it was answered
        open_route(page, base, f"inbox/{first}")
        page.wait_for_selector(".item-done")
        assert "already answered" in page.locator(".item-done").inner_text()
        # answering the last item leaves the empty inbox
        open_route(page, base, f"inbox/{second}")
        page.get_by_role("button", name="Mark as received").click()
        page.wait_for_function("location.hash === '#/inbox'")
        page.wait_for_selector("text=Nothing needs you")
