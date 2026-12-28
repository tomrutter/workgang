"""The demonstration scenarios seed a valid project (the e2e tests in tests/e2e run them; this checks the seed)."""
import subprocess

import pytest

from workgang import demos
from workgang.engine import Engine


@pytest.mark.parametrize("name", sorted(demos.SCENARIOS))
def test_scenario_seeds_a_clean_project(tmp_path, name, monkeypatch):
    if name == "restricted-sandboxed":     # the engine refuses to open it without a runtime; seeding needs none
        from workgang import sandbox
        monkeypatch.setattr(sandbox, "status", lambda settings, **kw: sandbox.Status(True, "test"))
    repo = demos.seed(tmp_path, name)
    assert subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout == ""
    assert (tmp_path / "origin.git").is_dir()
    e = Engine(repo)
    try:
        tasks = e.store.tasks()
        # every build task drives the fake runner, unless it names a CLI agent (the sandboxed demonstration)
        assert tasks and all(t.body.count("fake:") for t in tasks if str(t.kind) == "build" and not t.agent)
    finally:
        e.store.db.close()
    # the sample project's own tests pass before any work
    r = subprocess.run(demos.gate_command(), shell=True, cwd=repo, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_sample_project_is_shipped():
    assert (demos.PROJECTS / "inventory" / "inventory" / "store.py").is_file()
