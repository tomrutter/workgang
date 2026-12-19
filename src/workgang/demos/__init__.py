"""End-to-end demonstration scenarios (design: .workgang/reviews/T82.md).

A scenario seeds a throwaway repository: a copy of the sample project in ``projects/inventory`` (standard library
only, with its own tests), a bare ``origin`` remote, a ``.workgang/`` configuration whose gate runs the project's
tests, and the scenario's goal, plans and tasks. Each task body carries a brief for a real agent and ``fake:`` lines
for the fake runner, so the same plan drives the scripted tier (CI) and the live tier.

``workgang demo --scenario <name>`` serves one in the UI. The end-to-end tests in ``tests/e2e`` run them as real
``workgang`` processes. Nothing here arms fault points: that is done only by the test-only entry script.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..engine import Engine
from ..specs import SCHEMA_VERSION

PROJECTS = Path(__file__).resolve().parent / "projects"


@dataclass(frozen=True)
class Scenario:
    name: str
    title: str
    summary: str
    build: Callable[[Engine], None]
    max_tasks: int = 10
    config: str = ""   # extra TOML appended to .workgang/config.toml
    gate: str = ""     # extra keys for its [gate] table; "{gate}" stands for the project's test command (a TOML string)


SCENARIOS: dict[str, Scenario] = {}


def scenario(name: str, title: str, summary: str, max_tasks: int = 10, config: str = "", gate: str = ""):
    def register(fn: Callable[[Engine], None]) -> Callable[[Engine], None]:
        SCENARIOS[name] = Scenario(name, title, summary, fn, max_tasks, config, gate)
        return fn
    return register


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def gate_command(python: str = sys.executable) -> str:
    """The sample project's own test suite, as a gate and acceptance command."""
    return f'"{Path(python).as_posix()}" -m pytest -q -p no:cacheprovider'


def seed(root: Path, name: str, *, project: str = "inventory", remote: bool = True, land: str = "merge",
         python: str = sys.executable) -> Path:
    """Create ``root/repo`` (and ``root/origin.git``) for scenario ``name``; return the repository path.
    ``land="pr"`` lands through pull requests on ``origin`` (the end-to-end tests put a fake ``gh`` on PATH)."""
    sc = SCENARIOS[name]
    root = Path(root)
    repo = root / "repo"
    shutil.copytree(PROJECTS / project, repo, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    for c in (["init", "-b", "main"], ["config", "user.email", "demo@example.com"], ["config", "user.name", "Demo"],
              ["config", "core.autocrlf", "false"]):
        _git(repo, *c)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"{project} sample project")
    if remote:
        origin = root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
        _git(repo, "remote", "add", "origin", origin.as_posix())
        _git(repo, "push", "-q", "-u", "origin", "main")
    (repo / ".workgang").mkdir()
    gate = gate_command(python).replace("\\", "\\\\").replace('"', '\\"')
    (repo / ".workgang" / "config.toml").write_text(
        f'schema = {SCHEMA_VERSION}\n'
        f'[git]\nworktree_root = "{(root / "wt").as_posix()}"\nland = "{land}"\n'
        f'[gate]\ncommands = ["{gate}"]\n'
        + (sc.gate.replace("{gate}", f'"{gate}"').replace("{python}", python) + "\n" if sc.gate else "")
        + '[claude]\nrunner = "fake"\n' + ('[pr]\npoll_s = 1\n' if land == "pr" else "") + sc.config,
        encoding="utf-8", newline="\n")
    e = Engine(repo)
    try:
        e.init_project()
        sc.build(e)
        e.set_caps("unattended", max_tasks=sc.max_tasks, max_usd=5.0)
    finally:
        e.store.db.close()
    return repo


def tests_check(python: str = sys.executable) -> list[dict]:
    return [{"id": "tests", "kind": "command", "command": gate_command(python)}]


from . import scenarios  # noqa: E402,F401  (registers the scenarios)
