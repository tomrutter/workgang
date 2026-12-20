"""T91: real subprocesses killed under Workgang (git, and the gh of pull-request mode).

tests/e2e/shim.py stands in front of git and gh and holds, fails or kills one chosen call (``word@N:mode``):

- ``before``: Workgang is killed while it waits on the call, which never ran;
- ``after``: the call did its work, then Workgang was killed before it heard back;
- ``die``: git itself was killed before doing anything (exit 137);
- ``kill``: git was killed part-way (a rebase left in progress).

After each, the next unattended runs must finish every task exactly once, at a validated commit, with no
worktree, lock file or branch left behind. POSIX only: on Windows a ``git`` script on PATH is not found by
CreateProcess, which looks for ``git.exe``.
"""
import sys

import pytest
from harness import Demo, git

pytestmark = [pytest.mark.e2e,
              pytest.mark.skipif(sys.platform == "win32", reason="the git shim is a shell script (POSIX only)")]


def _check(d: Demo, before: str, name: str) -> None:
    d.run_until_settled()
    d.assert_consistent()
    rep = d.report(name)
    assert all(t["status"] == "done" and t["landed_sha"] for t in rep["tasks"]), rep["tasks"]
    subjects = git(d.repo, "log", "--format=%s", f"{before}..main").splitlines()
    for module in ("report", "search"):
        assert subjects.count(f"Add inventory.{module}") == 1, subjects
    locks = [p for p in (d.repo / ".git").rglob("*.lock")]
    assert not locks, locks


@pytest.mark.parametrize("spec", [
    "commit@1:before",        # Workgang killed during `git commit` of a worktree
    "rebase@1:before",        # killed while waiting on the rebase onto main
    "update-ref@1:after",     # main moved by update-ref, Workgang killed before it heard
])
def test_kill_workgang_during_git(tmp_path, spec):
    d = Demo(tmp_path, "crash", shim=True)
    before = d.main_sha()
    d.kill_held_call(d.hold_call(spec))
    _check(d, before, f"kill-git-{spec}")


@pytest.mark.parametrize("spec", [
    "update-ref@1:die",       # git killed before update-ref ran: main must not move, the landing retried
    "rebase@1:kill",          # git killed mid-rebase (first task)
    "rebase@2:kill",          # git killed mid-rebase (second task, on top of the first)
])
def test_kill_git_itself(tmp_path, spec):
    d = Demo(tmp_path, "crash", shim=True)
    before = d.main_sha()
    p = d.hold_call(spec)
    if spec.endswith(":kill"):
        assert (d.shim_dir / "rebase.killed").read_text(encoding="utf-8").strip() == "mid-rebase"
    assert d.wait(p, 180) == 0, d.last_log()    # the same run recovers by itself
    _check(d, before, f"kill-git-{spec}")


@pytest.mark.parametrize("spec", [
    "view@1:before",          # pull-request polling (`gh pr view`) interrupted
    "push@1:after",           # branch pushed to the temporary remote, Workgang killed before it heard
    "push@1:before",          # killed while the push waited
])
def test_interrupt_pr_polling_and_push(tmp_path, spec):
    d = Demo(tmp_path, "crash", land="pr", shim=True)
    before = d.main_sha()
    d.kill_held_call(d.hold_call(spec))
    _check(d, before, f"kill-pr-{spec}")
    assert sorted(pr["head"] for pr in d.pull_requests().values()) == ["workgang/T1", "workgang/T2"]
