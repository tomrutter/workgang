import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from workgang.config import Config  # noqa: E402
from workgang.engine import Engine  # noqa: E402
from workgang.runner.fake import FakeRunner  # noqa: E402

# The end-to-end sample projects (.workgang/reviews/T82.md) are copied into temporary repositories by the scenarios;
# their own tests are not part of Workgang's suite. (No conftest.py under tests/e2e: the test modules import this one
# as ``conftest``, and a second module of that name would shadow it.)
collect_ignore_glob = ["e2e/projects/*"]


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "proj"
    r.mkdir()
    git(r, "init", "-b", "main")
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "Test")
    (r / "README.md").write_text("hello\n")
    git(r, "add", "-A")
    git(r, "commit", "-m", "init")
    return r


@pytest.fixture
def engine(repo, tmp_path):
    (repo / ".workgang").mkdir()
    (repo / ".workgang" / "config.toml").write_text(
        f'[git]\nworktree_root = "{(tmp_path / "wt").as_posix()}"\n'
        '[gate]\ncommands = ["python -c \\"import sys; sys.exit(0)\\""]\n'
        '[claude]\nrunner = "fake"\n'
        '[questions]\nlive_wait_min_attended = 0\n'
    )
    e = Engine(repo, runner=FakeRunner())
    e.init_project()
    e.sync_from_files()
    return e


def run(coro):
    return asyncio.run(coro)
