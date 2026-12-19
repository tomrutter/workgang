"""T112: push notifications to a phone through ntfy (no network)."""
import pytest

from workgang import notify
from workgang.config import Config, redact
from workgang.doctor import run_checks

QUESTION = {"questions": [{"question": "Which database holds the customer list?"}]}


def notifier(tmp_path, **settings):
    cfg = Config.load(tmp_path)
    cfg.data["notify"].update(settings)
    n = notify.Notifier(cfg, lambda _t: "Secret project title")
    n.synchronous = True
    n.posted = []
    n._send = n.posted.append
    return n


def inbox_event(item_id, kind="question", payload=QUESTION):
    return {"task_id": "T7", "data": {"item": {"id": item_id, "type": kind, "open": True, "payload": payload}}}


@pytest.mark.parametrize("kind,priority,tag", [("permission", "high", "lock"), ("error", "high", "warning"),
                                               ("question", "default", "question"), ("pr", "low", "white_check_mark"),
                                               ("urgent", "urgent", "rotating_light")])
def test_ntfy_priority_and_tags_per_kind(kind, priority, tag):
    req = notify.build_request("ntfy", "https://ntfy.example/t", "T1 x", "detail", "", {"kind": kind})
    assert req.get_header("Priority") == priority
    assert req.get_header("Tags") == tag
    assert req.get_header("Authorization") is None


def test_ntfy_token_and_click_link(tmp_path, monkeypatch):
    monkeypatch.setenv("WG_NTFY_TOKEN", "tk_abc")
    n = notifier(tmp_path, webhook_url="https://ntfy.example/topic", format="ntfy",
                 ntfy_token_env="WG_NTFY_TOKEN", base_url="http://192.168.1.20:8765/")
    req = notify.build_request("ntfy", n.webhook_url(), "T7 has a question", "d",
                               n.link("question", {}, 42), {"kind": "question"}, token=n.ntfy_token())
    assert req.get_header("Authorization") == "Bearer tk_abc"
    assert req.get_header("Click") == "http://192.168.1.20:8765/#/inbox/42"
    # the token is never in config, and the env var's name isn't a secret
    assert redact(n.config.data)["notify"]["ntfy_token_env"] == "WG_NTFY_TOKEN"


def test_notification_links_to_the_exact_item(tmp_path):
    n = notifier(tmp_path, webhook_url="https://ntfy.example/t", base_url="http://box:8765")
    n.on_event("inbox", inbox_event(5))
    assert n.sent[-1]["link"] == "http://box:8765/#/inbox/5"
    assert n.escalate("question", "T7", QUESTION, ["T8", "T9", "T10"], item_id=6)
    assert n.sent[-1]["link"] == "http://box:8765/#/inbox/6"
    n.notify("pr", "T7", {"url": "https://github.com/o/r/pull/3", "state": "open"})
    assert n.sent[-1]["link"] == "https://github.com/o/r/pull/3"
    assert notifier(tmp_path, webhook_url="https://x.test/h").link("question", {}, 5) == ""


@pytest.mark.parametrize("level,has_title,has_text", [("full", True, True), ("title", True, False),
                                                      ("none", False, False)])
def test_detail_levels(tmp_path, level, has_title, has_text):
    n = notifier(tmp_path, webhook_url="https://ntfy.example/t", detail=level)
    n.on_event("inbox", inbox_event(1))
    msg = n.sent[-1]
    text = msg["head"] + msg["detail"]
    assert "T7" in msg["head"] and "question" in msg["head"]
    assert ("Secret project title" in text) is has_title
    assert ("customer list" in text) is has_text


def test_auto_detail_hides_text_on_public_ntfy(tmp_path):
    n = notifier(tmp_path, webhook_url="https://ntfy.sh/workgang-abcdefghijklmnopqrstu", format="ntfy")
    n.on_event("inbox", inbox_event(1, "permission", {"describe": "Bash(rm -rf build)"}))
    assert n.sent[-1]["head"] == "Workgang: T7 needs a permission" and n.sent[-1]["detail"] == ""
    n.escalate("permission", "T7", {"describe": "Bash(rm -rf build)"}, ["T8"], item_id=1)
    assert "rm -rf" not in n.sent[-1]["head"] + n.sent[-1]["detail"]
    # a self-hosted server keeps the full text
    n2 = notifier(tmp_path, webhook_url="https://ntfy.home.lan/wg", format="ntfy")
    n2.on_event("inbox", inbox_event(2))
    assert "customer list" in n2.sent[-1]["detail"]


def test_ntfy_body_is_never_empty():
    req = notify.build_request("ntfy", "https://ntfy.sh/t", "Workgang: T1 has a question", "", "", {"kind": "question"})
    assert req.data == b"Workgang: T1 has a question"


def test_topic_problem():
    assert "characters" in notify.topic_problem("https://ntfy.sh/workgang")
    assert "words" in notify.topic_problem("https://ntfy.sh/my-workgang-notifications")
    assert notify.topic_problem("https://ntfy.sh/my-workgang-notifications", token="tk") == ""
    assert notify.topic_problem("https://ntfy.home.lan/short") == ""
    assert notify.topic_problem(notify.random_topic_url()) == ""


def test_doctor_warns_about_guessable_topic(engine, monkeypatch):
    monkeypatch.setenv("WG_HOOK", "https://ntfy.sh/tom")
    cfg = engine.repo / ".workgang" / "config.toml"
    cfg.write_text(cfg.read_text() + '\n[notify]\nwebhook_url_env = "WG_HOOK"\nformat = "ntfy"\n')
    checks = {c.name: c for c in run_checks(engine.repo)}
    assert checks["Notification topic"].status == "warn"


def test_notify_test_reports_http_status(tmp_path, monkeypatch):
    n = notifier(tmp_path, webhook_url="https://ntfy.example/t", format="ntfy")
    seen = []

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(notify.urllib.request, "urlopen", lambda req, timeout: seen.append(req) or Resp())
    assert n.test() == "webhook: HTTP 200"
    assert seen[0].get_header("Title") == "Workgang: test notification"
    assert notifier(tmp_path).test().startswith("notifications are off")
