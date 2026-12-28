"""Task timeline, JSON export and redaction (T12)."""
import json
import os

import pytest
from conftest import git, run

from workgang import cli, redact, timeline
from workgang.engine import Engine
from workgang.models import TRANSITIONS, Status
from workgang.redact import Redactor, redact_export
from workgang.runner.fake import FakeRunner

httpx = pytest.importorskip("httpx")
from starlette.testclient import TestClient  # noqa: E402

from workgang.server import create_app  # noqa: E402

LOCAL = "http://127.0.0.1:8765"
SHA = "3f2a9c1b" * 5
FAKE_KEY = "sk-ant-api03-Zq7Xw2Lr9Tn4Ub8Kc1Vm6Hy3Pd5Fj0Ga2Es7Wo4Ri9Qx"
# a secret with no recognisable format: only the environment snapshot can catch it
FAKE_ENV_SECRET = "qPz81LmvTr0wX5kN"


def plan_of(engine):
    g = engine.create_goal("Ship it", auto_plan=False)
    return engine.create_plan(g.id, "Main plan", with_planner=False)


def fragments(secret: str) -> list[str]:
    """The secret and every 10-character piece of it: no trace means none of these appear."""
    return [secret] + [secret[i:i + 10] for i in range(0, len(secret) - 9)]


# ---- redact.py ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,kind", [
    (FAKE_KEY, "anthropic_key"),
    ("sk-proj-" + "a1B2c3D4e5" * 3, "openai_key"),
    ("ghp_" + "A1b2C3d4E5" * 3, "github_token"),
    ("github_pat_" + "11ABCDEFG0" * 3, "github_token"),
    ("AKIAIOSFODNN7EXAMPLE", "aws_key"),
    ("xoxb-1234567890-abcdefghij", "slack_token"),
    ("AIza" + "SyD-9tSrke72PouQMnMX-a7eZSW0jkFMBWY"[:35], "google_key"),
    ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U", "jwt"),
])
def test_known_formats_are_redacted(text, kind):
    out = Redactor().text(f"before {text} after")
    assert out == f"before [redacted:{kind}] after"


def test_headers_credentials_userinfo_and_query_values():
    r = Redactor()
    assert r.text("Authorization: Bearer abc.def-123456") == "Authorization: [redacted:authorization]"
    assert r.text('{"Proxy-Authorization": "Basic dXNlcjpwYXNz"}') == \
        '{"Proxy-Authorization": "[redacted:authorization]"}'
    assert r.text("curl -H 'X: y' --oauth2-bearer x; Bearer 9f8e7d6c5b4a") == \
        "curl -H 'X: y' --oauth2-bearer x; Bearer [redacted:credential]"
    assert r.text("git clone https://me:hunter2pass@example.com/r.git") == \
        "git clone https://[redacted:userinfo]@example.com/r.git"
    assert r.text("GET /cb?code=1&access_token=abcd1234efgh&x=2") == "GET /cb?code=1&access_token=[redacted:query]&x=2"
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nabc\n-----END RSA PRIVATE KEY-----"
    assert r.text(f"key:\n{pem}\nend") == "key:\n[redacted:private_key]\nend"
    # secret-named fields are redacted whatever their value looks like
    assert r({"headers": {"Authorization": "x"}, "password": "pw", "tokens": 12}) == \
        {"headers": {"Authorization": "[redacted:field:authorization]"}, "password": "[redacted:field:password]",
         "tokens": 12}


def test_shas_ids_states_paths_and_prose_are_kept():
    r = Redactor()
    text = (f"landed {SHA} on main ({'ab' * 32}); T12 merging -> done; src/workgang/redact.py; "
            "token expiry is short; Basic auth is off; the token handoff_context_tokens stays")
    assert r.text(text) == text
    assert r({"commit_sha": SHA, "token": SHA}) == {"commit_sha": SHA, "token": SHA}


def test_environment_and_config_values():
    env = {"MY_SERVICE_TOKEN": FAKE_ENV_SECRET, "HOME": "/home/me", "SSH_AUTH_SOCK": "/tmp/ssh-x/agent.1",
           "SHORT_KEY": "abc", "PLAIN": "not-a-secret-name", "CUSTOM": "custom-secret-value"}

    class Cfg:
        data = {"server": {"token": "server-token-123"}, "notify": {"webhook_url": "https://hooks.example/abc12345"}}

        def get(self, key, default=None):
            return ["CUSTOM"] if key == "redact.env" else default
    r = Redactor.from_env(env, cfg=Cfg())
    out = r.text(f"{FAKE_ENV_SECRET} /tmp/ssh-x/agent.1 abc not-a-secret-name custom-secret-value server-token-123 "
                 "https://hooks.example/abc12345")
    assert out == ("[redacted:env:MY_SERVICE_TOKEN] /tmp/ssh-x/agent.1 abc not-a-secret-name [redacted:env:CUSTOM] "
                   "[redacted:config:server.token] [redacted:config:notify.webhook_url]")


def test_redaction_is_idempotent():
    r = Redactor({"env:X": FAKE_ENV_SECRET})
    once = r({"a": f"Authorization: Bearer {FAKE_KEY} https://u:p4ssw0rd@h/x?token=zz9 {FAKE_ENV_SECRET}"})
    assert r(once) == once
    exported = redact_export([{"type": "assistant", "data": {"text": "hi"}}], redactor=r)
    assert redact_export(exported, redactor=r) == exported


def test_export_replaces_prompt_bodies_unless_asked():
    events = [{"type": "assistant", "payload": {"text": f"use {FAKE_KEY}"}},
              {"type": "tool_use", "payload": {"name": "Bash", "summary": "Bash(ls)", "input": {"command": "ls"}}},
              {"type": "run_start", "payload": {"message": "briefing", "model": "opus"}},
              {"type": "status", "payload": {"from": "ready", "to": "running", "pending_message": "do it"}}]
    out = redact_export(events, redactor=Redactor())
    stub = out[0]["payload"]["text"]
    assert stub["redacted"] == "prompt" and stub["chars"] == len("use [redacted:anthropic_key]")
    assert len(stub["sha256"]) == 12
    assert out[1]["payload"]["input"]["redacted"] == "prompt" and out[1]["payload"]["summary"] == "Bash(ls)"
    assert out[2]["payload"]["message"]["redacted"] == "prompt" and out[2]["payload"]["model"] == "opus"
    assert out[3]["payload"]["pending_message"]["redacted"] == "prompt" and out[3]["payload"]["to"] == "running"
    kept = redact_export(events, prompts=True, redactor=Redactor())
    assert kept[0]["payload"]["text"] == "use [redacted:anthropic_key]"


def test_engine_store_redacts_on_write(engine):
    assert engine.store.redactor is not None
    engine.store.emit("gate_failed", {"stage": "gate", "output": f"export KEY={FAKE_KEY}"}, task_id="T1",
                      reason=f"saw {FAKE_KEY}")
    (e,) = engine.store.events("T1")
    assert FAKE_KEY not in json.dumps(e) and "[redacted:anthropic_key]" in e["data"]["output"]


# ---- more shapes, evidence and security.env values (T126, finding M5) ------------------------------------
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
STRIPE = "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc"


@pytest.mark.parametrize("text,kind", [
    (STRIPE, "stripe_key"),
    ("sk_test_" + "51H8kQ2eZvKYlo2C0aBcD", "stripe_key"),
    ("rk_live_" + "51H8kQ2eZvKYlo2C0aBcD", "stripe_key"),
    ("glpat-" + "x1Y2z3W4v5U6t7S8r9Q0", "gitlab_token"),
    ("npm_" + "a1B2c3D4e5" * 3 + "F6g7H8", "npm_token"),
    ("pypi-AgEIcHlwaS5vcmc" + "CJGE0ZjBkMjM0LWQ5OWEtNGVhNS1iY2YyLWUxMDcx", "pypi_token"),
    ("ASIAIOSFODNN7EXAMPLE", "aws_key"),
])
def test_more_key_formats_are_redacted(text, kind):
    assert Redactor().text(f"before {text} after") == f"before [redacted:{kind}] after"


@pytest.mark.parametrize("text,expected", [
    # the shapes the review found unredacted
    (f"aws_secret_access_key = {AWS_SECRET}", "aws_secret_access_key = [redacted:aws_secret]"),
    (f"[default]\naws_secret_access_key={AWS_SECRET}\n", "[default]\naws_secret_access_key=[redacted:aws_secret]\n"),
    (f"STRIPE_SECRET_KEY={STRIPE}", "STRIPE_SECRET_KEY=[redacted:stripe_key]"),
    ("DATABASE_PASSWORD=hunter2hunter2", "DATABASE_PASSWORD=[redacted:secret_value]"),
    ("export DB_PASS=correcthorsebattery", "export DB_PASS=[redacted:secret_value]"),
    ('"password": "hunter2"', '"password": "[redacted:secret_value]"'),
    ('{\\"password\\": \\"hunter2\\"}', '{\\"password\\": \\"[redacted:secret_value]\\"}'),   # JSON in a string
    ("password: 'correct horse battery'", "password: '[redacted:secret_value]'"),
    ("client_secret: abc123DEF456ghi", "client_secret: [redacted:secret_value]"),
    ('apiKey = "AbCdEf123456"', 'apiKey = "[redacted:secret_value]"'),
    ("error: password=hunter22 rejected", "error: password=[redacted:secret_value] rejected"),
    ("mysql --password=s3cretpass -h db", "mysql --password=[redacted:secret_value] -h db"),
])
def test_secret_named_assignments_are_redacted(text, expected):
    r = Redactor()
    assert r.text(text) == expected
    assert r.text(expected) == expected   # idempotent


@pytest.mark.parametrize("text", [
    "max_tokens: 4096",
    'api_key_env = "MY_GATEWAY_KEY"',          # names the variable, not the key
    "token_url: https://auth.example.com/token",
    "password = getpass.getpass()",
    "self.password = user.password",
    "if password == 'x':",
    "Password: required",
    "TOKEN_FILE=/run/secrets/token",
    "password: ${DB_PASSWORD}",
    'pass_env = ["DATABASE_URL"]',
    "sort_key = created_at",
    "token: secret",
])
def test_code_prose_and_references_are_not_assignments_of_secrets(text):
    assert Redactor().text(text) == text


def test_security_env_and_pass_env_values_are_redacted_whatever_their_names():
    env = {"DATABASE_URL": "postgres://app@db.internal:5432/prod", "CODEX_HOME_ID": "acct-7781-zz",
           "UNLISTED": "postgres://other@db/x", "CERT_FILE": "/etc/ssl/cert.pem"}

    class Cfg:
        data = {"agents": {"codex": {"pass_env": ["CODEX_HOME_ID"], "env": {"CODEX_MODE": "plain-value-1"}}},
                "security": {"env": ["DATABASE_URL", "CERT_FILE"]}}

        def get(self, key, default=None):
            return {"security.env": self.data["security"]["env"], "agents": self.data["agents"]}.get(key, default)
    r = Redactor.from_env(env, cfg=Cfg())
    out = r.text("postgres://app@db.internal:5432/prod acct-7781-zz plain-value-1 postgres://other@db/x "
                 "/etc/ssl/cert.pem")
    assert out == ("[redacted:env:DATABASE_URL] [redacted:env:CODEX_HOME_ID] [redacted:config:agents.codex.env.CODEX_MODE] "
                   "postgres://other@db/x /etc/ssl/cert.pem")   # paths aren't secrets
    assert redact.env_names(Cfg()) == ["DATABASE_URL", "CERT_FILE", "CODEX_HOME_ID"]


def test_engine_redactor_takes_security_env_values(engine, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://app@db.internal:5432/prod")
    engine.config.data.setdefault("security", {})["env"] = ["DATABASE_URL"]
    engine.store.emit("gate_failed", {"output": "connecting to postgres://app@db.internal:5432/prod"}, task_id="T1")
    (e,) = engine.store.events("T1")
    assert "db.internal" not in json.dumps(e) and "[redacted:env:DATABASE_URL]" in e["data"]["output"]


def test_evidence_output_log_and_command_are_redacted(engine, repo, tmp_path):
    import sys
    from types import SimpleNamespace
    from workgang import evidence
    script = tmp_path / "leak.py"
    script.write_text(f"print('STRIPE_SECRET_KEY={STRIPE}')\nprint('aws_secret_access_key = {AWS_SECRET}')\n"
                      f"print('{FAKE_KEY}')\nprint('ok')\n")
    cmd = f'"{sys.executable}" "{script}" --token={FAKE_KEY}'
    task = SimpleNamespace(id="T9", session_id="", acceptance=[{"id": "leak", "kind": "command", "command": cmd}])
    (row,) = evidence.run_checks(engine.store, repo / ".workgang", task, repo, SHA, op_id="op1", timeout_s=60)
    log = (repo / row["log_path"]).read_text(encoding="utf-8")
    for text in (row["output"], log, row["command"], json.dumps(engine.store.evidence("T9"))):
        for secret in (STRIPE, AWS_SECRET, FAKE_KEY):
            assert not any(f in text for f in fragments(secret)), (secret, text)
    assert "[redacted:stripe_key]" in log and "[redacted:aws_secret]" in row["output"] and "ok" in log
    # a person's note is evidence too
    human = evidence.record_human(engine.store, task, {"id": "h", "kind": "human", "description": "looks right"}, "passed", sha=SHA, op_id="",
                                  by="tom", note=f"used {FAKE_KEY}")
    assert FAKE_KEY not in human["output"] and "[redacted:anthropic_key]" in human["output"]


def test_evidence_redaction_keeps_bytes_that_are_not_utf8():
    from workgang import evidence
    run_ = evidence.CheckRun("passed", 0, 0.0, 1.0, b"\xff\xfe PASSWORD=hunter2hunter2\n", 30)
    out = evidence.redacted(None, run_)
    assert out.output == b"\xff\xfe PASSWORD=[redacted:secret_value]\n"
    plain = evidence.CheckRun("passed", 0, 0.0, 1.0, b"\xff ok", 4)
    assert evidence.redacted(None, plain) is plain


def test_evidence_log_endpoint_redacts_logs_written_before(engine, repo):
    from workgang import evidence
    from workgang.service import Service
    folder = evidence.evidence_root(repo / ".workgang") / "T9"
    folder.mkdir(parents=True)
    (folder / "old.log").write_text(f"DATABASE_PASSWORD=hunter2hunter2 {FAKE_KEY}\n", encoding="utf-8")
    row = engine.store.insert_evidence({
        "task_id": "T9", "check_id": "c", "check_version": "v", "kind": "command", "command": "x", "required": 1,
        "sha": SHA, "op_id": "op", "session_id": "", "status": "passed", "exit_code": 0, "started_at": 0.0,
        "finished_at": 1.0, "output": "", "output_truncated": 0, "log_path": ".workgang/evidence/T9/old.log",
        "log_bytes": 10})
    import asyncio
    text = asyncio.run(Service(engine).evidence_log("T9", row["id"]))
    assert "hunter2hunter2" not in text and FAKE_KEY not in text and "[redacted:secret_value]" in text


# ---- timeline -------------------------------------------------------------------------------------------
def test_lifecycle_can_be_reconstructed_from_the_timeline_alone(engine):
    p = plan_of(engine)
    a = engine.create_task(p.id, "First", "build", "fake: write a.txt a\nfake: commit a")
    b = engine.create_task(p.id, "Second", "build", "fake: write b.txt b\nfake: commit b", [a.id])
    run(engine.wait_idle())
    with TestClient(create_app(engine, start_engine=False), base_url=LOCAL) as c:
        res = c.get(f"/api/tasks/{b.id}/timeline")
        assert res.status_code == 200
        events = res.json()["events"]
        assert c.get("/api/tasks/T999/timeline").status_code == 404
    # replay: every status record follows from the one before, starting where the task was created
    states = [(e["prev_state"], e["new_state"]) for e in events if e["type"] == "status"]
    assert states == [("blocked", "ready"), ("ready", "running"), ("running", "merging"), ("merging", "done")]
    for old, new in states:
        assert Status(new) in TRANSITIONS[Status(old)]
    assert states[-1][1] == engine.store.task(b.id).status
    # each step says who did it and why, in order, with the landed commit
    assert [e["id"] for e in events] == sorted(e["id"] for e in events)
    st = [e for e in events if e["type"] == "status"]
    assert [e["actor"] for e in st] == ["scheduler", "scheduler", "agent", "git"]
    assert all(e["reason"] and e["reason"] != "no reason given" for e in st)
    kinds = [e["type"] for e in events]
    assert kinds.index("run_start") < kinds.index("merged") < len(kinds) - 1
    merged = next(e for e in events if e["type"] == "merged")
    assert len(merged["commit_sha"]) == 40 and merged["commit_sha"] in git(engine.repo, "log", "--format=%H", "main")
    assert all(e["task_id"] == b.id and e["plan_id"] == p.id and e["goal_id"] == p.goal_id for e in events)
    assert all(e["ts"].endswith("Z") and e["summary"] for e in events)
    assert "assistant" not in kinds   # transcript only with ?all=1
    with TestClient(create_app(engine, start_engine=False), base_url=LOCAL) as c:
        assert "assistant" in [e["type"] for e in c.get(f"/api/tasks/{b.id}/timeline?all=1").json()["events"]]


def test_export_of_a_task_that_saw_a_fake_key_has_no_trace_of_it(repo, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ACME_SERVICE_TOKEN", FAKE_ENV_SECRET)
    (repo / ".workgang").mkdir()
    (repo / ".workgang" / "config.toml").write_text(
        f'[git]\nworktree_root = "{(tmp_path / "wt").as_posix()}"\n[gate]\ncommands = []\n[claude]\nrunner = "fake"\n')
    engine = Engine(repo, runner=FakeRunner())   # snapshots the environment, as `workgang serve` does
    engine.init_project()
    p = plan_of(engine)
    body = (f"Call the API with {FAKE_KEY} and header 'Authorization: Bearer {FAKE_KEY}'.\n"
            f"The service token is {FAKE_ENV_SECRET}.\nfake: write a.txt a\nfake: commit a")
    t = engine.create_task(p.id, "Leaky", "build", body)
    run(engine.wait_idle())
    engine.store.emit("user_message", {"text": f"try {FAKE_KEY} / {FAKE_ENV_SECRET}"}, task_id=t.id, actor="user",
                      reason=f"pasted {FAKE_KEY}")
    assert engine.store.task(t.id).status == Status.DONE
    with TestClient(create_app(engine, start_engine=False), base_url=LOCAL) as c:
        res = c.get(f"/api/tasks/{t.id}/timeline", params={"export": 1})
        assert "attachment" in res.headers["content-disposition"]
        doc = res.json()
        with_prompts = c.get(f"/api/tasks/{t.id}/timeline", params={"export": 1, "include_prompts": 1}).text
    assert doc["format"] == "workgang-events" and doc["prompts"] == "redacted"
    types = [e["type"] for e in doc["events"]]
    assert {"status", "run_start", "assistant", "user_message", "merged"} <= set(types)
    run_start = next(e for e in doc["events"] if e["type"] == "run_start")
    assert run_start["payload"]["message"]["redacted"] == "prompt"
    # the CLI export is the same record
    cli.main(["events", "--repo", str(repo), "--task", t.id, "--json", "--include-prompts"])
    cli_text = capsys.readouterr().out
    assert [e["id"] for e in json.loads(cli_text)["events"]] == [e["id"] for e in doc["events"]]
    for text in (json.dumps(doc), with_prompts, cli_text):
        for frag in fragments(FAKE_KEY) + fragments(FAKE_ENV_SECRET):
            assert frag not in text
    assert "[redacted:" in with_prompts and "Call the API with" in with_prompts


def test_cli_events_prints_a_timeline(engine, capsys):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Solo", "build", "fake: write s.txt s\nfake: commit s")
    run(engine.wait_idle())
    cli.main(["events", "--repo", str(engine.repo), "--task", t.id])
    out = capsys.readouterr().out
    assert "ready -> running" in out and "merging -> done" in out and "scheduler" in out
    assert "Fake runner" not in out
    cli.main(["events", "--repo", str(engine.repo), "--all", "--limit", "3"])
    assert len(capsys.readouterr().out.strip().splitlines()) == 3
    with pytest.raises(SystemExit):
        cli.main(["events", "--repo", str(engine.repo), "--task", "T999"])


def test_timeline_resolves_goal_for_legacy_rows(engine):
    p = plan_of(engine)
    t = engine.create_task(p.id, "Old", "external")
    rec = timeline.record({"id": 1, "v": 0, "ts": 0, "type": "status", "goal_id": "", "plan_id": p.id,
                           "task_id": t.id, "data": {"from": "ready", "to": "done"}}, {p.id: p.goal_id})
    assert rec["goal_id"] == p.goal_id and rec["ts"] == "1970-01-01T00:00:00.000Z"
    assert list(rec) == list(timeline.FIELDS)


def test_default_redactor_snapshots_the_environment(monkeypatch):
    monkeypatch.setattr(redact, "_default", None)
    monkeypatch.setenv("SOME_API_KEY", FAKE_ENV_SECRET)
    assert redact.redact_secrets({"x": FAKE_ENV_SECRET}) == {"x": "[redacted:env:SOME_API_KEY]"}
    monkeypatch.setattr(redact, "_default", None)
    assert os.environ["SOME_API_KEY"] == FAKE_ENV_SECRET
