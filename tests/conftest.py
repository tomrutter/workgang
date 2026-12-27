import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from workgang.config import Config  # noqa: E402
from workgang.engine import Engine  # noqa: E402
from workgang.runner.fake import FakeRunner  # noqa: E402

# End-to-end demonstrations (tests/e2e, design .workgang/reviews/T82.md) start real `workgang` processes and take
# longer, so they run only when selected with `-m e2e`. (No conftest.py under tests/e2e: test modules import this
# one as ``conftest``, and a second module of that name would shadow it.)
def pytest_collection_modifyitems(config, items):
    if "e2e" in (config.getoption("-m") or ""):
        return
    skip = pytest.mark.skip(reason="end-to-end demonstration; run with -m e2e")
    for item in items:
        if "e2e" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _generous_wait_idle(monkeypatch):
    """``Engine.wait_idle`` gives up after 30 seconds by default. That is only a safety net, and busy CI runners
    (Windows, with tests spread over every CPU) can take longer than that for a healthy run, so tests wait up to
    120 seconds. A test that passes returns as soon as the engine is idle, so this costs nothing."""
    original = Engine.wait_idle

    async def wait_idle(self, timeout: float = 120):
        return await original(self, timeout)

    monkeypatch.setattr(Engine, "wait_idle", wait_idle)


@pytest.fixture(autouse=True)
def _no_server_token(monkeypatch, tmp_path_factory):
    """`workgang serve` reads its token from ``WORKGANG_TOKEN`` or a file in your user configuration folder (T121):
    keep the developer's own out of every test."""
    monkeypatch.delenv("WORKGANG_TOKEN", raising=False)
    monkeypatch.delenv("WORKGANG_CONTROL_KEY", raising=False)
    monkeypatch.setenv("WORKGANG_TOKEN_FILE", str(tmp_path_factory.mktemp("usercfg") / "server-token"))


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
