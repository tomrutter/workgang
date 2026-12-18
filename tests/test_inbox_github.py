"""The inbox on GitHub issues (G2, T69), with a fake gh."""
import pytest

from conftest import run

from workgang import inbox_github as ig
from workgang.models import InboxType, Status
from workgang.redact import Redactor

SECRET = "sk-ant-api03-SECRETSECRETSECRETSECRET"


class FakeIssues:
    def __init__(self, perms=None):
        self.issues = {}          # number -> {title, body, labels, open, comments: [..]}
        self.perms = perms or {"tom": "admin"}
        self.next_comment = 100

    def create_issue(self, title, body, labels):
        n = len(self.issues) + 1
        self.issues[n] = {"title": title, "body": body, "labels": labels, "open": True, "comments": []}
        return n, f"https://github.com/o/r/issues/{n}"

    def comment_issue(self, number, body, user="workgang-bot"):
        self.next_comment += 1
        self.issues[number]["comments"].append({"id": self.next_comment, "user": user, "body": body})

    def close_issue(self, number):
        self.issues[number]["open"] = False

    def issue_comments(self, number):
        return list(self.issues[number]["comments"])

    def permission(self, user):
        return self.perms.get(user, "read")

    def says(self, number, user, body):
        self.comment_issue(number, body, user=user)

    def bot_replies(self, number):
        return [c["body"] for c in self.issues[number]["comments"] if c["user"] == "workgang-bot"]


def plan_of(engine):
    g = engine.create_goal("Ship it", auto_plan=False)
    return engine.create_plan(g.id, "Main plan", with_planner=False)


def ask(engine, body="fake: ask Which colour?"):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Ask", "build", body)
    run(engine.wait_idle())
    assert engine.store.task(t.id).status == Status.NEEDS_INPUT
    return t


def test_sync_posts_each_item_once_and_redacts(engine):
    t = ask(engine)
    item = engine.store.inbox()[0]
    engine.store.db.execute("UPDATE inbox SET payload=? WHERE id=?",
                            ('{"questions":[{"id":"q1","question":"Which colour?","header":"Colour","options":'
                             '[{"label":"Red","description":""},{"label":"Blue","description":""}],'
                             f'"multiSelect":false}}],"context":"key {SECRET}"}}', item.id))
    gh = FakeIssues()
    r = ig.sync(engine, gh, Redactor({"env:ANTHROPIC_API_KEY": SECRET}))
    assert r.opened == [1]
    issue = gh.issues[1]
    assert issue["title"] == f"[{t.id}] Question: Which colour?"
    assert issue["labels"] == ["workgang", "workgang:question"]
    assert "1. **Red**" in issue["body"] and "How to answer" in issue["body"]
    assert SECRET not in issue["body"]
    assert ig.sync(engine, gh).opened == []            # de-duplicated across runs (mapping is in state)
    assert len(gh.issues) == 1


def test_an_answer_by_number_continues_the_task_and_closes_the_issue(engine):
    t = ask(engine)
    item = engine.store.inbox()[0]
    q = item.payload["questions"][0]
    gh = FakeIssues()
    ig.sync(engine, gh)
    gh.says(1, "tom", "Blue" if not q.get("options") else "1")
    r = run(ig.respond(engine, gh))
    assert r.answered == [item.id]
    assert not engine.store.inbox_item(item.id).open
    assert gh.issues[1]["open"] is False
    assert "recorded" in gh.bot_replies(1)[-1]
    assert engine.store.task(t.id).status in (Status.READY, Status.RUNNING, Status.DONE, Status.MERGING)


def test_a_malformed_answer_gets_the_format_explained(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Doc", "review", "fake: review .workgang/reviews/x.md")
    run(engine.wait_idle())
    (item,) = engine.store.inbox()
    assert item.type == InboxType.REVIEW
    gh = FakeIssues()
    ig.sync(engine, gh)
    gh.says(1, "tom", "looks fine I guess")
    r = run(ig.respond(engine, gh))
    assert r.answered == [] and r.refused
    assert "/approve" in gh.bot_replies(1)[-1]
    assert engine.store.inbox_item(item.id).open
    gh.says(1, "tom", "/request-changes")
    run(ig.respond(engine, gh))
    assert "needs a reason" in gh.bot_replies(1)[-1]
    gh.says(1, "tom", "/approve ship it")
    assert run(ig.respond(engine, gh)).answered == [item.id]
    assert engine.store.task(t.id).status != Status.NEEDS_INPUT


def test_a_commenter_without_write_access_is_refused(engine):
    ask(engine)
    item = engine.store.inbox()[0]
    gh = FakeIssues(perms={"tom": "write", "stranger": "read"})
    ig.sync(engine, gh)
    gh.says(1, "stranger", "1")
    r = run(ig.respond(engine, gh))
    assert r.answered == [] and "no write access" in r.refused[0]
    assert "ignored" in gh.bot_replies(1)[-1]
    assert engine.store.inbox_item(item.id).open
    run(ig.respond(engine, gh))                        # seen comments aren't processed twice
    assert len(gh.bot_replies(1)) == 1


def test_items_answered_elsewhere_close_their_issue(engine):
    ask(engine)
    item = engine.store.inbox()[0]
    gh = FakeIssues()
    ig.sync(engine, gh)
    run(engine.respond(item.id, {"text": "green"}))
    r = ig.sync(engine, gh)
    assert r.closed == [1] and gh.issues[1]["open"] is False


def test_respond_reads_every_open_issue_not_just_the_trigger(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "A", "build", "fake: ask First?")
    b = engine.create_task(p.id, "B", "build", "fake: ask Second?")
    run(engine.wait_idle())
    gh = FakeIssues()
    ig.sync(engine, gh)
    gh.says(1, "tom", "yes")
    gh.says(2, "tom", "no")
    r = run(ig.respond(engine, gh, issue=None))
    assert len(r.answered) == 2
    assert {engine.store.task(a.id).status, engine.store.task(b.id).status} <= {
        Status.READY, Status.RUNNING, Status.DONE, Status.MERGING}


@pytest.mark.parametrize("text,expected", [
    ("2", {"answers": {"q1": "Blue"}}),
    ("blue", {"answers": {"q1": "Blue"}}),
    ("something else", {"answers": {"q1": "something else"}}),
    ('```json\n{"text": "free"}\n```', {"text": "free"}),
])
def test_parse_question_answers(text, expected):
    item = type("I", (), {"type": InboxType.QUESTION, "payload": {"questions": [
        {"id": "q1", "question": "Colour?", "options": [{"label": "Red"}, {"label": "Blue"}]}]}})()
    assert ig.parse(item, text) == expected


def test_parse_rejects_an_option_number_out_of_range_and_a_line_count_mismatch():
    one = type("I", (), {"type": InboxType.QUESTION, "payload": {"questions": [
        {"id": "q1", "question": "Colour?", "options": [{"label": "Red"}]}]}})()
    with pytest.raises(ig.AnswerError, match="no option 3"):
        ig.parse(one, "3")
    two = type("I", (), {"type": InboxType.QUESTION, "payload": {"questions": [
        {"id": "q1", "question": "A?"}, {"id": "q2", "question": "B?"}]}})()
    with pytest.raises(ig.AnswerError, match="2 questions"):
        ig.parse(two, "only one line")
    assert ig.parse(two, "1. yes\n2. no") == {"answers": {"q1": "yes", "q2": "no"}}


def test_github_command(engine, repo, monkeypatch, capsys):
    from workgang.cli import main
    from workgang.engine import Engine
    ask(engine)
    gh = FakeIssues()
    monkeypatch.setattr(Engine, "_gh", lambda self: gh)
    main(["github", "sync-inbox", "--repo", str(repo)])
    assert "opened 1 issue" in capsys.readouterr().out
    gh.says(1, "tom", "blue")
    main(["github", "respond", "--repo", str(repo), "--issue", "1"])
    assert "answered 1 item" in capsys.readouterr().out
