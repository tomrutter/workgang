"""The agent backend contract (T38 section 3, T39): one suite run against the fake backend and the Claude
backend with a stand-in for the SDK client. Each scenario checks the event-order rules: ``started`` first
(unless the run fails before a session exists), exactly one terminal event, and it is last.

The last tests are the "scheduler depends only on the protocol" check: an import lint over the engine and
the task state machine."""
import ast
import asyncio
import dataclasses
import re
import sys
from pathlib import Path

import pytest

from workgang.config import Config
from workgang.models import Kind, Task
from workgang.runner import (AgentBackend, Bridge, BridgeHost, Capabilities, Session, SessionSpec, StreamSession,
                             Timeouts, UnsupportedOperation, drive, make_backend, profile_backend, record)
from workgang.runner import capabilities as capmatrix
from workgang.runner.claude import ClaudeBackend
from workgang.runner.cli import CliBackend, cli_capabilities
from workgang.runner.fake import FakeBackend
from workgang.runner.protocol import EVENTS, TERMINAL

SRC = Path(__file__).resolve().parents[1] / "src" / "workgang"


# ---- hosts -------------------------------------------------------------------------------------------
def make_host(tmp_path, *, answer=None, allow=("Bash(git status*)",), role="task"):
    from workgang import permissions
    bridge = Bridge()
    asked = []

    async def ask(qs, context, source):
        asked.append(source)
        return answer

    def check(tool, args):
        return permissions.check(tool, args, list(allow), tmp_path, [], [])

    host = BridgeHost(bridge, check=check, cwd=tmp_path, ask=ask, role=role)
    host.asked = asked
    return host


def spec_for(tmp_path, body="", role="task", budget=None):
    t = Task(id="T1", plan_id="P1", title="x", kind=Kind.BUILD, body=body)
    return SessionSpec(task_id="T1", cwd=tmp_path, message="go", role=role, task=t, budget_usd=budget,
                       timeouts=Timeouts(stall_s=10, task_s=30))


# ---- the Claude backend over a stand-in SDK client ---------------------------------------------------
class FakeClient:
    script: list = []
    last_options = None
    current = None

    def __init__(self, options=None):
        FakeClient.last_options = options
        FakeClient.current = self
        self.queries = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def query(self, msg):
        self.queries.append(msg)

    async def receive_response(self):
        opts = FakeClient.last_options
        for item in (FakeClient.script.pop(0) if FakeClient.script else []):
            if callable(item):
                await item(opts)
                continue
            yield item


class Scenario:
    """Builds the same scenario for each backend: a backend, a spec and (for Claude) the SDK script."""

    def __init__(self, kind, tmp_path, monkeypatch):
        self.kind, self.tmp_path, self.monkeypatch = kind, tmp_path, monkeypatch
        self.host = None
        if kind == "claude":
            self.sdk = pytest.importorskip("claude_agent_sdk")
            monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
            monkeypatch.setattr(self.sdk, "ClaudeSDKClient", FakeClient)
            FakeClient.script = []

    def backend(self) -> AgentBackend:
        if self.kind == "fake":
            return FakeBackend()
        return make_backend("claude", Config.load(self.tmp_path))

    def result(self, **kw):
        if self.kind != "claude":
            return None
        sdk = self.sdk
        base = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                    session_id="S1", total_cost_usd=0.25, usage=None, result="done")
        base.update(kw)
        names = set(sdk.ResultMessage.__dataclass_fields__)
        return sdk.ResultMessage(**{k: v for k, v in base.items() if k in names})

    def init(self):
        if self.kind != "claude":
            return None
        return self.sdk.SystemMessage(subtype="init", data={"session_id": "S1"})

    def text(self, s):
        if self.kind != "claude":
            return None
        return self.sdk.AssistantMessage(content=[self.sdk.TextBlock(text=s)], model="m")

    # the scenarios: (fake: lines, Claude script); the Claude script gets the host through self.host
    def setup(self, name):
        h = lambda: self.host  # noqa: E731
        if name == "complete":
            async def complete(_o):
                h().signal("complete", {"summary": "did it"})
            return "fake: write a.txt hi", [[self.init(), self.text("working"), complete, self.result()]]
        if name == "question_parked":
            async def ask(o):
                r = await o.can_use_tool("AskUserQuestion", {"questions": [{"question": "Which DB?"}]}, None)
                assert r.behavior == "deny" and r.interrupt
            return "fake: askuq Which DB?", [[self.init(), ask, self.result()]]
        if name == "question_live":
            async def ask(o):
                r = await o.can_use_tool("AskUserQuestion", {"questions": [{"question": "Which DB?"}]}, None)
                assert r.behavior == "allow"

            async def complete(_o):
                h().signal("complete", {"summary": "did it"})
            return "fake: askuq Which DB?", [[self.init(), ask, complete, self.result()]]
        if name == "permission":
            async def gate(o):
                g = o.hooks["PreToolUse"][0].hooks[0]
                r = await g({"tool_name": "Bash", "tool_input": {"command": "rm -rf build"}}, "t1", None)
                assert r["hookSpecificOutput"]["permissionDecision"] == "deny"
            return "fake: permission rm -rf build", [[self.init(), gate, self.result(is_error=True, subtype="error")]]
        if name == "failure":
            return "fake: fail boom", [[self.init(), self.result(is_error=True, subtype="error", result="boom")]]
        if name == "rate_limited":
            return "fake: limit", [[self.init(), self.result(is_error=True, subtype="error",
                                                             result="Claude usage limit reached")]]
        if name == "hang":
            async def forever(_o):
                await asyncio.sleep(60)
            return "fake: sleep 60", [[self.init(), forever, self.result()]]
        if name == "mail":
            async def tool_call(o):
                out = await o.hooks["PostToolUse"][0].hooks[0]({}, "tu1", None)
                assert out["hookSpecificOutput"]["additionalContext"].endswith("use tabs")
                h().signal("complete", {"summary": "ok"})
            return "fake: wait_mail 2", [[self.init(), tool_call, self.result()]]
        raise KeyError(name)

    async def start(self, name, **host_kw):
        body, script = self.setup(name)
        self.host = make_host(self.tmp_path, **host_kw)
        if self.kind == "claude":
            FakeClient.script = script
        backend = self.backend()
        spec = spec_for(self.tmp_path, body)
        return await backend.start(spec, self.host), spec


@pytest.fixture(params=["fake", "claude"])
def scenario(request, tmp_path, monkeypatch):
    return Scenario(request.param, tmp_path, monkeypatch)


async def collect(session: Session, timeouts=Timeouts(stall_s=10, task_s=30)):
    events = []
    terminal = await drive(session, timeouts, events.append)
    return events, terminal


def check_order(events, *, started=True):
    names = [e.event for e in events]
    assert all(n in EVENTS for n in names), names
    assert sum(n in TERMINAL for n in names) == 1, names
    assert names[-1] in TERMINAL, names
    if started:
        assert names[0] == "started", names
        assert names.count("started") == 1


# ---- the contract ------------------------------------------------------------------------------------
def test_backends_implement_the_protocol(scenario):
    backend = scenario.backend()
    assert isinstance(backend, AgentBackend)
    caps = backend.capabilities()
    assert caps.resume and caps.live_messages != "none"


def test_start_progress_and_completion(scenario):
    async def go():
        session, _ = await scenario.start("complete")
        assert isinstance(session, Session) and session.status() == "starting"
        events, terminal = await collect(session)
        return session, events, terminal
    session, events, terminal = asyncio.run(go())
    check_order(events)
    assert events[0].payload["backend"] == scenario.kind and events[0].payload["resumed"] is False
    assert any(e.event == "progress" and e.payload["kind"] == "text" for e in events)
    assert terminal.event == "completed" and terminal.payload["signal"] == "complete"
    assert scenario.host.bridge.completed is not None
    assert session.status() == "ended" and session.ref
    usage = [e for e in events if e.event == "usage"]
    assert usage and usage[-1].payload["cost_usd"] == session.usage().cost_usd > 0


def test_question_parked(scenario):
    async def go():
        session, _ = await scenario.start("question_parked", answer=None)
        return await collect(session)
    events, terminal = asyncio.run(go())
    check_order(events)
    (q,) = [e for e in events if e.event == "user_question"]
    assert q.payload["source"] == "AskUserQuestion" and q.payload["questions"][0]["question"] == "Which DB?"
    assert terminal.event == "completed" and terminal.payload["signal"] == "question"
    assert scenario.host.bridge.questions[0]["question"] == "Which DB?"
    assert scenario.host.asked == ["AskUserQuestion"]


def test_question_answered_live(scenario):
    async def go():
        session, _ = await scenario.start("question_live", answer={"answers": {"q1": "SQLite"}})
        return await collect(session)
    events, terminal = asyncio.run(go())
    check_order(events)
    assert scenario.host.bridge.questions is None             # answered in the run: nothing parked
    assert terminal.event == "completed" and terminal.payload["signal"] == "complete"


def test_permission_denied_once_by_the_host(scenario):
    async def go():
        session, _ = await scenario.start("permission")
        return await collect(session)
    events, terminal = asyncio.run(go())
    check_order(events)
    perms = [e for e in events if e.event == "permission_required"]
    assert len(perms) == 1 and perms[0].payload["command"] == "rm -rf build"
    assert scenario.host.bridge.permission == perms[0].payload
    assert scenario.host.outcome() == "permission"
    assert not (scenario.tmp_path / "build").exists()


def test_failure(scenario):
    async def go():
        session, _ = await scenario.start("failure")
        return await collect(session)
    events, terminal = asyncio.run(go())
    check_order(events)
    assert terminal.event == "failed" and terminal.payload["code"] == "backend_error"
    assert "boom" in terminal.payload["message"]


def test_rate_limit_is_a_failure_code(scenario):
    async def go():
        session, _ = await scenario.start("rate_limited")
        return await collect(session)
    events, terminal = asyncio.run(go())
    check_order(events)
    assert terminal.event == "failed" and terminal.payload["code"] == "rate_limited"


def test_cancellation_ends_with_interrupted(scenario):
    async def go():
        session, _ = await scenario.start("hang")
        events = []

        async def consume():
            return await drive(session, Timeouts(stall_s=30, task_s=60), events.append)
        task = asyncio.ensure_future(consume())
        for _ in range(200):
            if events:
                break
            await asyncio.sleep(0.01)
        await session.interrupt("the user cancelled", grace_s=2)
        terminal = await asyncio.wait_for(task, 5)
        return events, terminal, session
    events, terminal, session = asyncio.run(go())
    check_order(events)
    assert terminal.event == "interrupted" and terminal.payload == {"reason": "the user cancelled", "by": "user"}
    assert session.status() == "ended"


def test_watchdog_interrupts_a_stalled_session(scenario):
    async def go():
        session, _ = await scenario.start("hang")
        return await collect(session, Timeouts(stall_s=0.3, task_s=30))
    events, terminal = asyncio.run(go())
    check_order(events)
    assert events[-1].event == "interrupted" and events[-1].payload["by"] == "watchdog"
    assert terminal.event == "failed" and terminal.payload["code"] == "stalled"


def test_live_message_is_delivered(scenario):
    async def go():
        session, _ = await scenario.start("mail")
        assert session.send_message("Message from the user: use tabs") == "live"
        return await collect(session), session
    (events, terminal), session = asyncio.run(go())
    check_order(events)
    delivered = [e for e in events if e.event == "progress" and e.payload["kind"] == "message_delivered"]
    assert delivered and "use tabs" in delivered[0].payload["text"]
    assert session.pending_messages() == []
    assert session.send_message("too late") == "queued"       # the session has ended


def test_resume_reports_the_reference(scenario):
    async def go():
        body, script = scenario.setup("complete")
        scenario.host = make_host(scenario.tmp_path)
        if scenario.kind == "claude":
            FakeClient.script = script
        session = await scenario.backend().resume("S1", "carry on", spec_for(scenario.tmp_path, body), scenario.host)
        return await collect(session)
    events, terminal = asyncio.run(go())
    check_order(events)
    assert events[0].payload["resumed"] is True and events[0].payload["ref"] in ("S1",)
    if scenario.kind == "claude":
        assert FakeClient.last_options.resume == "S1" and FakeClient.current.queries[0] == "carry on"


def test_claude_auth_failure_comes_before_any_session(tmp_path, monkeypatch):
    sdk = pytest.importorskip("claude_agent_sdk")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(sdk, "ClaudeSDKClient", None)

    async def go():
        session = await make_backend("claude", Config.load(tmp_path)).start(spec_for(tmp_path), make_host(tmp_path))
        return await collect(session)
    events, terminal = asyncio.run(go())
    check_order(events, started=False)
    assert terminal.event == "failed" and terminal.payload["code"] == "auth"


# ---- the CLI backend (a scripted Python "agent", portable on Windows) ---------------------------------
def _cli(tmp_path, code):
    return make_backend("x", type("C", (), {"get": lambda self, k, d=None: {"agents": {"x": {
        "type": "cli", "command": [sys.executable, "-c", code]}}}.get(k, d)})())


def test_cli_backend_completion_and_queued_messages(tmp_path):
    backend = _cli(tmp_path, "print('working'); print('WORKGANG-RESULT: done'); print('All good.')")
    assert backend.capabilities().live_messages == "none" and not backend.capabilities().resume

    async def go():
        host = make_host(tmp_path)
        session = await backend.start(spec_for(tmp_path), host)
        assert session.send_message("hi") == "queued"
        return (await collect(session)), host
    (events, terminal), host = asyncio.run(go())
    check_order(events)
    assert events[0].payload["argv"][0].lower().startswith("python")
    assert terminal.event == "completed" and terminal.payload["signal"] == "complete"
    assert host.bridge.completed == "All good."


def test_cli_backend_without_a_marker_fails(tmp_path):
    async def go():
        session = await _cli(tmp_path, "print('bye')").start(spec_for(tmp_path), make_host(tmp_path))
        return await collect(session)
    events, terminal = asyncio.run(go())
    check_order(events)
    assert terminal.event == "failed" and terminal.payload["code"] == "no_signal"


# ---- storage (T38 decision 2) -------------------------------------------------------------------------
def test_records_keep_transcript_names_and_store_lifecycle_as_session():
    from workgang.runner import SessionEvent
    assert record(SessionEvent("progress", {"kind": "text", "text": "hi"})) == ("assistant", {"text": "hi"})
    assert record(SessionEvent("progress", {"kind": "message_delivered", "text": "m", "via": "tool"}))[0] \
        == "mail_delivered"
    typ, data = record(SessionEvent("tool_requested", {"id": "t", "tool": "Bash", "native": "Bash",
                                                       "summary": "Bash(ls)", "input": {}, "category": "exec"}))
    assert typ == "tool_use" and data["name"] == "Bash" and data["summary"] == "Bash(ls)"
    assert record(SessionEvent("completed", {"signal": "complete", "summary": "x"})) == \
        ("session", {"event": "completed", "signal": "complete", "summary": "x"})
    typ, data = record(SessionEvent("usage", {"cost_usd": 1.0, "turn": {"subtype": "success", "text": "words"}}))
    assert typ == "session" and data["turn"] == {"subtype": "success"}


def test_stream_session_emits_one_terminal_event():
    async def producer(s: StreamSession):
        s.started("R1")
        s.fail("crashed", "first")
        s.complete("ignored")
        s.progress("text", "ignored too")

    async def go():
        return await collect(StreamSession(producer, backend="t"))
    events, terminal = asyncio.run(go())
    assert [e.event for e in events] == ["started", "failed"] and terminal.payload["message"] == "first"


# ---- capability declarations (T40) --------------------------------------------------------------------
DOCS = Path(__file__).resolve().parents[1] / "docs" / "models-and-agents.md"


def test_docs_capability_matrix_matches_the_declarations():
    block = capmatrix.current(DOCS.read_text(encoding="utf-8"))
    assert block is not None, "docs/models-and-agents.md lost its capability-matrix markers"
    assert block == capmatrix.block(), \
        "the capability matrix is stale: run python -m workgang.runner.capabilities docs/models-and-agents.md"
    head = block.splitlines()[1]
    for title in ("Claude", "Codex", "Gemini", "Copilot CLI"):
        assert f"| {title} |" in head
    for f in dataclasses.fields(Capabilities):      # every declared capability has a row
        assert f"| `{f.name}`:" in block


def test_reference_declarations():
    by = {t: b.capabilities() for t, b in capmatrix.reference_backends()}
    claude, codex, gemini, copilot = by["Claude"], by["Codex"], by["Gemini"], by["Copilot CLI"]
    assert claude.handoff_summaries and claude.reports_cost and claude.tool_gating == "per_call" and claude.takeover
    assert codex.resume and not codex.summarise and codex.session_identity == "at_exit"
    assert not gemini.resume and not copilot.resume and gemini.session_identity == "none"
    for cli in (codex, gemini, copilot):
        assert cli.live_messages == "none" and not cli.live_questions and cli.workgang_tools == "markers"
        assert not cli.reports_cost and cli.budget_enforcement == "none" and cli.efforts == () and cli.reviewer
    assert cli_capabilities({"preset": "claude"}).efforts == claude.efforts    # effort_args: takes effort


def test_claude_with_local_models_reports_no_cost():
    cfg = Config({"claude": {"auth": "local", "model": "qwen3-coder"}})
    caps = ClaudeBackend(cfg).capabilities()
    assert not caps.reports_cost and caps.budget_enforcement == "none" and "context" in caps.usage


def test_capabilities_validate():
    with pytest.raises(ValueError):
        Capabilities(live_messages="sometimes")
    with pytest.raises(ValueError):
        Capabilities(usage=frozenset({"vibes"}))
    with pytest.raises(ValueError, match="unknown capability"):
        Capabilities.from_dict({"teleport": True})
    caps = Capabilities.from_dict({"resume": False, "usage": ["turns"]})
    assert not caps.resume and caps.usage == frozenset({"turns"}) and not caps.handoff_summaries
    assert caps.as_dict()["usage"] == ["turns"]


def test_cli_profile_can_declare_less_but_not_more():
    caps = CliBackend({"preset": "codex", "capabilities": {"resume": False, "reviewer": False}}).capabilities()
    assert not caps.resume and not caps.reviewer
    for claim in ({"live_messages": "tool_boundary"}, {"summarise": True}, {"tool_gating": "per_call"}):
        with pytest.raises(ValueError, match="can't declare"):
            CliBackend({"preset": "codex", "capabilities": claim})
    with pytest.raises(ValueError, match="can't declare resume"):
        CliBackend({"preset": "gemini", "capabilities": {"resume": True}})


LIMITED = Capabilities(resume=False, summarise=False, live_messages="none", live_questions=False,
                       usage=frozenset({"turns"}), budget_enforcement="none", reviewer=False, takeover=False,
                       efforts=(), session_identity="none", model_selection=False)


def test_limited_fake_backend_refuses_what_it_does_not_declare(tmp_path):
    backend = FakeBackend(LIMITED)
    assert backend.capabilities() is LIMITED

    async def go():
        host = make_host(tmp_path)
        with pytest.raises(UnsupportedOperation, match="capability `resume`"):
            await backend.resume("x", "go", spec_for(tmp_path), host)
        with pytest.raises(UnsupportedOperation, match="capability `summarise`"):
            await backend.summarise("x", spec_for(tmp_path))
        with pytest.raises(UnsupportedOperation, match="capability `reviewer`"):
            await backend.start(spec_for(tmp_path, role="reviewer"), host)
        session = await backend.start(spec_for(tmp_path, body="fake: sleep 0.05"), host)
        assert session.send_message("hello") == "queued"          # live_messages = none
        events, _ = await collect(session)
        check_order(events)
        started = next(e for e in events if e.event == "started")
        assert started.payload["ref"] == ""                       # session_identity = none
        assert session.usage().cost_usd is None and session.usage().cost_source == "none"

    asyncio.run(go())


def test_cli_backend_refuses_resume_and_summaries_clearly(tmp_path):
    backend = CliBackend({"preset": "gemini"}, "gemini")

    async def go():
        with pytest.raises(UnsupportedOperation, match="gemini.*resume"):
            await backend.resume("x", "go", spec_for(tmp_path), make_host(tmp_path))
        with pytest.raises(UnsupportedOperation, match="summarise"):
            await backend.summarise("x", spec_for(tmp_path))

    asyncio.run(go())


def test_fake_profile_declares_capabilities():
    backend = profile_backend("lite", {"type": "fake", "capabilities": {"live_messages": "none", "efforts": []}})
    assert backend.name == "lite"
    caps = backend.capabilities()
    assert caps.live_messages == "none" and caps.efforts == () and caps.resume


def test_host_without_live_questions_parks_at_once(tmp_path):
    from workgang import permissions
    bridge, asked = Bridge(), []

    async def ask(qs, context, source):
        asked.append(source)
        return {"q1": "yes"}

    host = BridgeHost(bridge, check=lambda t, a: permissions.check(t, a, [], tmp_path, [], []), cwd=tmp_path,
                      ask=ask, live=False)
    assert asyncio.run(host.ask([{"question": "Which?"}], "", "ask_user")) is None
    assert asked == [] and bridge.questions and host.outcome() == "question"


# ---- the scheduler and the task state machine depend only on the protocol -----------------------------
CORE = ["engine.py", "models.py", "store.py", "dag.py", "merge.py", "scopes.py", "ledger.py"]
PROTOCOL_NAMES = {"AgentBackend", "Bridge", "BridgeHost", "Capabilities", "Host", "Session", "SessionEvent",
                  "SessionRef", "SessionSpec", "Summary", "Timeouts", "ToolDecision", "Usage", "default_backend_name",
                  "drive", "make_backend", "profile_backend", "record", "to_result"}
BACKEND_WORDS = re.compile(r"\b(ClaudeRunner|CliRunner|FakeRunner|ClaudeBackend|CliBackend|FakeBackend|"
                           r"claude_agent_sdk|supports_resume|make_runner|RunContext|RunResult)\b|getattr\(runner")


@pytest.mark.parametrize("name", CORE)
def test_core_imports_only_the_protocol(name):
    tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level and (node.module or "").startswith("runner"):
            assert node.module == "runner", f"{name} imports {node.module}: use the runner package's protocol"
            names = {a.name for a in node.names}
            assert names <= PROTOCOL_NAMES, f"{name} imports {names - PROTOCOL_NAMES} from runner"
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith(("claude_agent_sdk", "workgang.runner.")) for a in node.names)


@pytest.mark.parametrize("name", CORE)
def test_core_names_no_backend(name):
    text = (SRC / name).read_text(encoding="utf-8")
    hits = sorted({m.group(0) for m in BACKEND_WORDS.finditer(text)})
    assert not hits, f"{name} mentions {hits}; go through runner.protocol"
