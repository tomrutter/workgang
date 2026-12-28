"""Release tests for 0.3, backend compatibility (the external review's section 7; task T61).

One named test per release gate:

- a fake backend can exercise start, progress, question, failure, cancellation and completion;
- a backend lacking structured questions reports that limitation clearly;
- the scheduler has no backend-specific conditionals for ordinary lifecycle operations.

Everything runs on the engine with no provider calls: the scripted fake backend, the CLI backend driving a stand-in
agent CLI (a Python script started through ``sys.executable``, so it runs on Windows too) and a recorded provider
response from ``tests/fixtures/provider``. Fixtures live in this module, not a conftest."""
from __future__ import annotations

import ast
import asyncio
import json
import re
import sys
import time
from pathlib import Path

import pytest
from conftest import git, run

from workgang.engine import Engine
from workgang.models import InboxType, Status
from workgang.runner.fake import FakeBackend
from workgang.service import Service

SRC = Path(__file__).resolve().parents[2] / "src" / "workgang"
PROVIDER = Path(__file__).resolve().parents[1] / "fixtures" / "provider"

# A stand-in agent CLI. It reads its briefing, as a real one would, and the task body says what to do: ``MODE=...``.
# It reports through WORKGANG-RESULT lines, the only channel a CLI backend has.
STAND_IN = r'''
import pathlib, subprocess, sys, time
brief = pathlib.Path(".workgang-briefing.md").read_text(encoding="utf-8")
print("stand-in agent: reading the briefing", flush=True)
if "MODE=hang" in brief:
    end = time.monotonic() + 60
    while time.monotonic() < end:
        time.sleep(0.05)
    sys.exit(0)
if "MODE=fail" in brief:
    print("boom: the stand-in agent fell over")
    sys.exit(1)
if "MODE=question" in brief and "SQLite" not in brief:
    print("WORKGANG-RESULT: question Which database?")
    sys.exit(0)
pathlib.Path("src").mkdir(exist_ok=True)
pathlib.Path("src/agent.txt").write_bytes(b"written by the stand-in agent\n")
subprocess.run(["git", "add", "src/agent.txt"], check=True)
subprocess.run(["git", "commit", "-qm", "stand-in agent work"], check=False)
print("WORKGANG-RESULT: done")
print("Added src/agent.txt.")
'''

# The same four scripts for the fake backend and for the stand-in CLI
FAKE_BODIES = {
    "complete": "fake: write src/agent.txt done\nfake: commit add agent.txt",
    "question": "fake: ask Which database?",
    "fail": "fake: fail boom: the fake agent fell over",
    "hang": "fake: sleep 60",
}
CLI_BODIES = {k: f"MODE={k}" for k in FAKE_BODIES}


# ---- fixtures --------------------------------------------------------------------------------------------------
def _write_config(repo: Path, tmp_path: Path, extra: str = "") -> None:
    (repo / ".workgang").mkdir(exist_ok=True)
    (repo / ".workgang" / "config.toml").write_text(
        f'[git]\nworktree_root = "{(tmp_path / "wt").as_posix()}"\n'
        '[gate]\ncommands = ["python -c \\"import sys; sys.exit(0)\\""]\n'
        '[claude]\nrunner = "fake"\n'
        '[questions]\nlive_wait_min_attended = 0\n' + extra, encoding="utf-8", newline="\n")


@pytest.fixture
def stand_in(tmp_path) -> Path:
    path = tmp_path / "stand_in_agent.py"
    path.write_text(STAND_IN, encoding="utf-8", newline="\n")
    return path


@pytest.fixture
def project(repo, tmp_path, stand_in):
    """An engine on the fake backend, with two more agent profiles: ``standin`` (the CLI backend running the stand-in
    agent) and ``lookalike`` (a fake backend under another name, with no resume and no live questions)."""
    _write_config(repo, tmp_path)
    e = Engine(repo, runner=FakeBackend())
    e.init_project()
    e.sync_from_files()
    e.config.data["agents"] = {
        "standin": {"type": "cli", "command": [sys.executable, str(stand_in), "{prompt}"]},
        "lookalike": {"type": "fake", "capabilities": {"resume": False, "summarise": False,
                                                       "live_questions": False, "live_messages": "none"}},
    }
    return e


def _plan(engine: Engine) -> str:
    g = engine.create_goal("Backends", auto_plan=False)
    return engine.create_plan(g.id, "Backend compatibility", with_planner=False).id


def _session_events(engine: Engine, task_id: str, event: str | None = None) -> list[dict]:
    """The backend's lifecycle events for a task, as stored (T38 decision 2: ``type = "session"``, ``actor =
    backend``)."""
    return [e for e in engine.store.events(task_id) if e["type"] == "session" and e["actor"] == "backend"
            and (event is None or e["data"]["event"] == event)]


def _trail(engine: Engine, task_id: str) -> list[tuple[str, str, str]]:
    return [(e["prev_state"], e["new_state"], e["actor"]) for e in engine.store.events(task_id)
            if e["type"] == "status"]


async def _until_started(engine: Engine, task_id: str, timeout: float = 30.0) -> None:
    """Tick the scheduler until the task's session has reported ``started`` (polled, with a deadline)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        await engine.tick()
        if _session_events(engine, task_id, "started"):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"{task_id} never started a session")


async def _lifecycle(engine: Engine, plan: str, bodies: dict[str, str], agent: str = "") -> dict[str, str]:
    """Run the four scripts through the engine as a user would: a completing task, a question answered from the
    inbox, a failure, and a cancellation of a running session. Returns the task ids by script."""
    ids = {k: engine.create_task(plan, f"{k} via {agent or 'default'}", "build", body, agent=agent).id
           for k, body in bodies.items()}
    await _until_started(engine, ids["hang"])
    await engine.task_action(ids["hang"], "cancel")
    await engine.wait_idle()
    (item,) = engine.store.inbox(task_id=ids["question"])
    await engine.respond(item.id, {"answers": {"q1": "SQLite"}})
    await engine.wait_idle()
    return ids


# ---- 1. a fake backend exercises the whole lifecycle --------------------------------------------------------------
def test_a_fake_backend_exercises_start_progress_question_failure_cancellation_and_completion(project, repo):
    engine = project
    plan = _plan(engine)
    ids = run(_lifecycle(engine, plan, FAKE_BODIES))
    done, asked, failed, cancelled = (ids[k] for k in ("complete", "question", "fail", "hang"))

    # start: every task that ran opened a session, announced by the backend, and the engine kept its reference
    for tid in ids.values():
        (first, *_) = _session_events(engine, tid)
        assert first["data"]["event"] == "started" and first["data"]["backend"] == "fake"
        assert engine.store.task(tid).session_id == first["data"]["ref"]

    # progress: the transcript and usage reached the event log
    assert any(e["type"] == "assistant" and e["actor"] == "backend" for e in engine.store.events(done))
    assert any(e["type"] == "tool_use" and e["data"]["name"] == "Write" for e in engine.store.events(done))
    assert _session_events(engine, done, "usage")

    # question: the session ended its turn on a question, which went to the inbox as answer options would; the
    # answer resumed the same session and the task finished
    (q,) = _session_events(engine, asked, "user_question")
    assert q["data"]["questions"][0]["question"] == "Which database?"
    (item,) = engine.store.inbox(open_only=False, task_id=asked)
    assert item.type == InboxType.QUESTION and not item.open and "limitations" not in item.payload
    runs = [c for c in engine.runner.calls if c["task"] == asked]
    assert len(runs) == 2 and "SQLite" in runs[1]["message"]
    assert [e["data"]["resumed"] for e in _session_events(engine, asked, "started")] == [False, True]
    assert engine.store.task(asked).status == Status.DONE

    # failure: a failed session is an error with the backend's message, in the task and in the inbox
    (f,) = _session_events(engine, failed, "failed")
    assert f["data"]["code"] == "backend_error" and "fell over" in f["data"]["message"]
    t = engine.store.task(failed)
    assert t.status == Status.ERROR and "fell over" in t.error
    assert any(i.type == InboxType.ERROR for i in engine.store.inbox(task_id=failed))

    # cancellation: the running session was interrupted by the user, nothing landed, the worktree is gone
    (i,) = _session_events(engine, cancelled, "interrupted")
    assert i["data"]["by"] == "user"
    assert not _session_events(engine, cancelled, "completed")
    assert engine.store.task(cancelled).status == Status.CANCELLED
    assert not engine.git.worktree_exists(cancelled) and cancelled not in engine.running

    # completion: exactly one terminal event per run, and the work is on main
    for tid in ids.values():
        terminal = [e for e in _session_events(engine, tid) if e["data"]["event"] in ("completed", "failed",
                                                                                     "interrupted")]
        assert len(terminal) == len(_session_events(engine, tid, "started"))
    (c,) = _session_events(engine, done, "completed")
    assert c["data"]["signal"] == "complete"
    assert engine.store.task(done).status == Status.DONE
    assert git(repo, "show", "main:src/agent.txt").strip() == "done"



# ---- 2. a backend without structured questions says so -------------------------------------------------------------
def test_a_backend_lacking_structured_questions_reports_that_limitation_clearly(project, repo):
    engine = project
    plan = _plan(engine)
    cli = engine.create_task(plan, "Pick a database (CLI agent)", "build", CLI_BODIES["question"], agent="standin")
    fake = engine.create_task(plan, "Pick a database (no live questions)", "build", FAKE_BODIES["question"],
                              agent="lookalike")
    full = engine.create_task(plan, "Pick a database (full backend)", "build", FAKE_BODIES["question"])
    run(engine.wait_idle())

    # what the agent declares, before any run: the agents page and `workgang doctor` name the missing capability
    # and what Workgang does without it
    agents = {a["name"]: a for a in run(Service(engine, local=True).agents_list())["agents"]}
    gaps = {g["capability"]: g for g in agents["standin"]["capabilities"]["unavailable"]}
    assert gaps["live_questions"]["effect"].startswith("A question ends the run and waits in the inbox")
    assert gaps["workgang_tools"]["value"] == "markers" and "WORKGANG-RESULT" in gaps["workgang_tools"]["effect"]
    assert not {"live_questions", "workgang_tools"} & {g["capability"] for g in
                                                       agents["fake"]["capabilities"]["unavailable"]}
    from workgang.doctor import capability_lines
    lacks = "\n".join(capability_lines(engine.capabilities_for("standin")))
    assert "lacks live_questions" in lacks and "lacks workgang_tools (markers)" in lacks

    # the question itself: a plain-text question with no options, not live, and an inbox item that says why
    for tid in (cli.id, fake.id, full.id):
        assert engine.store.task(tid).status == Status.NEEDS_INPUT
    (q,) = _session_events(engine, cli.id, "user_question")
    assert q["data"]["live"] is False and q["data"]["source"] == "marker"
    assert q["data"]["questions"] == [{"question": "Which database?"}]          # no answer options to offer
    (item,) = engine.store.inbox(task_id=cli.id)
    assert item.type == InboxType.QUESTION and not item.payload.get("live")
    live_q, markers = item.payload["limitations"]
    assert "agent 'standin'" in live_q and "`live_questions` is off" in live_q and "next run" in live_q
    assert "agent 'standin'" in markers and "`markers`" in markers and "no answer options" in markers
    # a fake backend declaring the same gap gets the same words: the message comes from the capability
    (item_fake,) = engine.store.inbox(task_id=fake.id)
    (only,) = item_fake.payload["limitations"]
    assert only == live_q.replace("'standin'", "'lookalike'")
    # ...and a backend with structured, live questions gets none
    (item_full,) = engine.store.inbox(task_id=full.id)
    assert "limitations" not in item_full.payload

    # answering still works: the CLI agent starts afresh with the answer in its briefing and finishes
    run(engine.respond(item.id, {"answers": {"q1": "SQLite"}}))
    run(engine.wait_idle())
    t = engine.store.task(cli.id)
    assert t.status == Status.DONE, t.error
    assert "Added src/agent.txt." in t.outcome
    assert [e["data"]["resumed"] for e in _session_events(engine, cli.id, "started")] == [False, False]


# ---- 3. no backend-specific branches in the scheduler ---------------------------------------------------------------
# The modules that schedule tasks and move them through their lifecycle (start, progress, questions, failures,
# cancellation, completion, merging).
SCHEDULER = ["engine.py", "models.py", "store.py", "dag.py", "merge.py", "scopes.py", "ledger.py"]
BACKEND_NAMES = {"claude", "fake", "cli", "codex", "gemini", "copilot"}
BACKEND_CLASSES = re.compile(r"\b(Claude|Cli|Fake)(Backend|Runner)\b|\bclaude_agent_sdk\b")


def _backend_conditionals(source: str) -> list[str]:
    """Every place in ``source`` that tests which backend is in use: a comparison with a backend's name, a type or
    class test, a ``.name`` comparison on a backend, runner or session, an ``isinstance`` against a backend class, or
    a mention of a concrete backend class or the Claude SDK."""
    hits = [f"{source.count(chr(10), 0, m.start()) + 1}: {m.group(0)}" for m in BACKEND_CLASSES.finditer(source)]

    def text(n: ast.AST) -> str:
        return ast.unparse(n).lower()

    def strings(n: ast.AST) -> set[str]:
        items = n.elts if isinstance(n, (ast.Tuple, ast.List, ast.Set)) else [n]
        return {i.value.lower() for i in items if isinstance(i, ast.Constant) and isinstance(i.value, str)}

    for node in ast.walk(ast.parse(source)):
        bad = False
        if isinstance(node, ast.Compare):
            sides = [node.left, *node.comparators]
            bad = any(strings(s) & BACKEND_NAMES for s in sides)
            bad = bad or any(isinstance(s, ast.Call) and text(s.func) == "type" for s in sides)
            bad = bad or any(isinstance(s, ast.Attribute) and (s.attr in ("__class__", "__name__") or (
                s.attr == "name" and re.search(r"runner|backend|session", text(s.value)))) for s in sides)
        elif isinstance(node, ast.Match):
            bad = bool(re.search(r"runner|backend|agent", text(node.subject)))
        elif isinstance(node, ast.Call) and text(node.func) in ("isinstance", "issubclass") and len(node.args) == 2:
            bad = bool(re.search(r"backend|runner|session\b", text(node.args[1])))
        if bad:
            hits.append(f"{node.lineno}: {ast.unparse(node)[:160]}")
    return hits


class Unbranded:
    """Any object that implements the protocol, under a name and class the engine has never heard of."""

    def __init__(self, inner: FakeBackend) -> None:
        self._inner = inner
        self.name = inner.name

    def __getattr__(self, attr):
        return getattr(self._inner, attr)


def test_the_scheduler_has_no_backend_specific_conditionals_for_ordinary_lifecycle_operations(
        project, repo, tmp_path):
    # statically: the scheduler and the task state machine never ask which backend is in use...
    for planted in ('if self.runner.name == "claude":\n    pass', 'ok = isinstance(backend, CliBackend)',
                    'ok = type(self.runner) is FakeBackend', 'x = 1 if prof["type"] in ("cli", "codex") else 2'):
        assert _backend_conditionals(planted), planted              # (the check does find such branches)
    for name in SCHEDULER:
        hits = _backend_conditionals((SRC / name).read_text(encoding="utf-8"))
        assert not hits, f"{name} branches on the backend in use:\n" + "\n".join(hits)
    # ...and it reaches backends only through the protocol and the registry (the runner package), never a backend
    for name in SCHEDULER:
        for node in ast.walk(ast.parse((SRC / name).read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level and (node.module or "").startswith("runner"):
                assert node.module == "runner", f"{name} imports workgang.{node.module}"

    # in behaviour: the same lifecycle gives the same status changes, by the same actors, on four backends that share
    # nothing but the protocol: the fake, a fake under another name with fewer capabilities, the CLI backend running
    # a stand-in agent, and an unknown class under an unknown name
    engine = project
    plan = _plan(engine)
    trails = {}
    for agent, bodies in (("", FAKE_BODIES), ("lookalike", FAKE_BODIES), ("standin", CLI_BODIES)):
        ids = run(_lifecycle(engine, _plan(engine), bodies, agent))
        trails[agent or "fake"] = {k: _trail(engine, tid) for k, tid in ids.items()}
    engine.runner = Unbranded(FakeBackend(name="zebra"))
    ids = run(_lifecycle(engine, _plan(engine), FAKE_BODIES))
    trails["zebra"] = {k: _trail(engine, tid) for k, tid in ids.items()}
    assert {e["data"]["backend"] for e in _session_events(engine, ids["complete"], "started")} == {"zebra"}

    reference = trails["fake"]
    assert reference["complete"][-1][1] == "done" and reference["question"][-1][1] == "done"
    assert reference["fail"][-1][1] == "error" and reference["hang"][-1][1] == "cancelled"
    for name, trail in trails.items():
        assert trail == reference, f"the {name} backend took a different path: {json.dumps(trail)}"

    # a failure the provider reports, replayed from a recording, is classified the same way whatever the backend
    fixture = PROVIDER / "codex.usage-limit.json"
    engine.config.data["agents"]["recorded"] = {
        "type": "cli", "command": [sys.executable, str(PROVIDER / "agent_stub.py"), str(fixture), "{prompt}"]}
    cli_limited = engine.create_task(plan, "Recorded usage limit", "build", agent="recorded")
    fake_limited = engine.create_task(plan, "Scripted usage limit", "build", "fake: limit 355560")
    run(engine.wait_idle())
    for tid in (cli_limited.id, fake_limited.id):
        (f,) = _session_events(engine, tid, "failed")
        assert f["data"]["code"] == "rate_limited" and f["data"]["retry_at"] > time.time() + 3600
    assert _trail(engine, cli_limited.id) == _trail(engine, fake_limited.id)
