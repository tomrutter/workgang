"""Shared fixtures for the release acceptance tests (tests/acceptance).

The ``repo`` and ``engine`` fixtures (a git repository and an Engine on the fake backend) come from the top-level
``tests/conftest.py``. Everything here is deterministic: no real agent, no network, no sleeps; tests wait for
the engine to be idle (``Engine.wait_idle``, which polls with a deadline)."""
from __future__ import annotations

import copy
import sys
from collections.abc import Callable

import pytest

from workgang.engine import Engine
from workgang.runner.fake import FakeRunner


def py(code: str) -> str:
    """A shell command that runs ``code`` with this Python (an acceptance check's ``command``)."""
    return f'"{sys.executable}" -c "{code}"'


@pytest.fixture
def plan(engine):
    """A goal and an empty plan to add tasks to; returns the plan id."""
    g = engine.create_goal("Release", auto_plan=False)
    return engine.create_plan(g.id, "Release plan", with_planner=False).id


@pytest.fixture
def restart() -> Callable[[Engine], Engine]:
    """Simulate a new Workgang process: a new Engine on the same repository and database, with the old one's
    configuration, reconciled as ``workgang serve`` does at start-up."""
    def go(engine: Engine) -> Engine:
        e2 = Engine(engine.repo, runner=FakeRunner())
        e2.config.data = copy.deepcopy(engine.config.data)
        e2.github = engine.github
        e2.sync_from_files()
        e2.recover()
        return e2
    return go


def status_events(engine: Engine, task_id: str) -> list[dict]:
    return [e for e in engine.store.events(task_id) if e["type"] == "status"]


def ever_ran(engine: Engine, task_id: str) -> bool:
    """Whether the task ever had a session started (a ``run_start`` event or a ``running`` status)."""
    return any(e["type"] == "run_start" or (e["type"] == "status" and e["data"].get("to") == "running")
               for e in engine.store.events(task_id))
