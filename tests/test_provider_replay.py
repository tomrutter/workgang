"""Replay recorded provider responses (T92): what the Claude Agent SDK and the agent CLIs really say for a usage limit,
a 429, an overloaded API and an expired or refused sign-in, through each backend and the engine.

Each fixture in tests/fixtures/provider/ must be classified correctly, and the task must park with the right inbox
item and retry time without spending a fix attempt."""
import datetime as dt
import json
import sys
import time
from pathlib import Path

import pytest
from conftest import run

from workgang.models import InboxType, Status
from workgang.runner.protocol import classify_failure, retry_after

FIXTURES = Path(__file__).parent / "fixtures" / "provider"
STUB = FIXTURES / "agent_stub.py"
CASES = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(FIXTURES.glob("*.json"))}
CLI = sorted(k for k, v in CASES.items() if v["backend"] == "cli")
SDK = sorted(k for k, v in CASES.items() if v["backend"] == "claude-sdk")


def expected_wait(case, now):
    """Seconds until the limit resets, as the response says, or None when it doesn't say."""
    exp = case["expect"]
    if "resets_at" in exp:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(exp["resets_at"]["zone"])
        except Exception:   # no tz database here (Windows without tzdata): Workgang uses the local clock
            tz = None
        local = dt.datetime.fromtimestamp(now, tz) if tz else dt.datetime.fromtimestamp(now).astimezone()
        at = local.replace(hour=exp["resets_at"]["hour"], minute=exp["resets_at"]["minute"], second=0, microsecond=0)
        if at.timestamp() <= now:
            at += dt.timedelta(days=1)
        return at.timestamp() - now
    return exp.get("retry_after_s")


def test_every_fixture_names_its_source_and_holds_no_secret():
    assert len(CLI) >= 9 and len(SDK) >= 4
    for name, case in CASES.items():
        assert case.get("source"), name
        text = json.dumps(case)
        for bad in ("sk-ant-", "Bearer ", "@gmail.com", "ghp_"):
            assert bad not in text, f"{name} holds something that looks like a secret ({bad})"
    kinds = {name.split(".")[0] for name in CASES}
    assert kinds == {"claude-sdk", "claude-cli", "codex", "gemini"}


@pytest.mark.parametrize("name", CLI)
def test_text_is_classified_and_its_reset_time_read(name):
    case = CASES[name]
    now = time.time()
    text = case["output"].replace("{reset_epoch}", str(int(now + case.get("reset_in_s", 0))))
    assert classify_failure(text) == case["expect"]["code"]
    if case["expect"]["code"] == "rate_limited":
        want, got = expected_wait(case, now), retry_after(text, now)
        if want is None:
            assert got is None
        else:
            assert got is not None and got - now == pytest.approx(want, abs=2)


def assert_parked(engine, task_id, case, started):
    task = engine.store.task(task_id)
    assert task.fix_attempts == 0, "an environment failure must not spend a fix attempt"
    (item,) = engine.store.inbox(task_id=task_id)
    assert item.type == InboxType.ERROR
    if case["expect"]["code"] == "auth":
        assert task.status == Status.NEEDS_INPUT and item.payload["kind"] == "auth"
        return
    assert task.status == Status.READY and item.payload["kind"] == "rate_limit"
    want = expected_wait(case, started)
    if want is None:   # no reset time in the response: limits.usage_limit_backoff_min, said to be an estimate
        assert "estimate" in item.payload["reason"]
        assert engine.paused_until - started == pytest.approx(30 * 60, abs=60)
    else:
        assert item.payload["retry_at"] - started == pytest.approx(want, abs=5)
        assert engine.paused_until == pytest.approx(item.payload["retry_at"])


def plan_of(engine):
    g = engine.create_goal("Replay", auto_plan=False)
    return engine.create_plan(g.id, "Replay", with_planner=False)


@pytest.mark.parametrize("name", CLI)
def test_cli_backend_parks_the_task(engine, name):
    case = CASES[name]
    engine.config.data.setdefault("agents", {})["replay"] = {
        "type": "cli", "command": [sys.executable, str(STUB), str(FIXTURES / f"{name}.json"), "{prompt}"]}
    t = engine.create_task(plan_of(engine).id, "Replay", "build", agent="replay")
    started = time.time()
    run(engine.wait_idle())
    failed = [e["data"] for e in engine.store.events(t.id) if e["type"] == "session"
              and e["data"].get("event") == "failed"]
    assert failed and failed[-1]["code"] == case["expect"]["code"]
    assert_parked(engine, t.id, case, started)


# ---- the Claude Agent SDK, through ClaudeBackend with a stand-in client ---------------------------------------
def sdk_messages(sdk, case, now):
    out = []
    for step in case["sdk"]:
        if "rate_limit_event" in step:
            ev = step["rate_limit_event"]
            info = sdk.types.RateLimitInfo(status=ev["status"], resets_at=int(now + ev["resets_in_s"]),
                                           rate_limit_type=ev.get("rate_limit_type"))
            out.append(sdk.RateLimitEvent(rate_limit_info=info, uuid="u1", session_id="S1"))
        else:
            base = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                        session_id="S1", total_cost_usd=0.01, usage=None, result="")
            base.update(step["result"])
            fields = set(sdk.ResultMessage.__dataclass_fields__)
            out.append(sdk.ResultMessage(**{k: v for k, v in base.items() if k in fields}))
    return out


@pytest.mark.parametrize("name", SDK)
def test_claude_sdk_backend_parks_the_task(engine, monkeypatch, name):
    sdk = pytest.importorskip("claude_agent_sdk")
    from workgang.runner.claude import ClaudeBackend
    case = CASES[name]
    started = time.time()
    script = sdk_messages(sdk, case, started)

    class Client:
        def __init__(self, options=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def query(self, msg):
            pass

        async def receive_response(self):
            for m in script:
                yield m

    monkeypatch.setattr(sdk, "ClaudeSDKClient", Client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    engine.config.data["claude"].update(runner="claude", auth="api_key")
    engine.runner = ClaudeBackend(engine.config)
    t = engine.create_task(plan_of(engine).id, "Replay", "build")
    run(engine.wait_idle())
    failed = [e["data"] for e in engine.store.events(t.id) if e["type"] == "session"
              and e["data"].get("event") == "failed"]
    assert failed and failed[-1]["code"] == case["expect"]["code"]
    assert_parked(engine, t.id, case, started)
