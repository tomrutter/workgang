import os
import subprocess
import time
from pathlib import Path

import pytest
from conftest import git

from workgang import merge
from workgang.gitops import Git, GitError


def _commit(cwd, name, text, msg):
    (cwd / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-m", msg)
    return git(cwd, "rev-parse", "HEAD")


def _setup(repo, tmp_path):
    g = Git(repo, worktree_root=tmp_path / "wt")
    wt = g.create_worktree("T1")
    tip = _commit(wt, "feature.txt", "f\n", "feature")
    return g, wt, tip


def test_land_moves_main_by_compare_and_swap(repo, tmp_path):
    g, _wt, tip = _setup(repo, tmp_path)
    old = g.head()
    res = g.land("T1", tip, old)
    assert res.ok and res.landed_sha == tip and res.checkout_synced
    assert g.head() == tip and (repo / "feature.txt").exists()
    assert git(repo, "status", "--porcelain") == ""
    assert git(repo, "rev-parse", "workgang/pre-T1") == old
    assert "workgang: land T1" in git(repo, "reflog", "-1", "--format=%gs", "main")


def test_land_refuses_when_main_moved(repo, tmp_path):
    g, _wt, tip = _setup(repo, tmp_path)
    stale = g.head()
    moved = _commit(repo, "other.txt", "o\n", "someone else")
    res = g.land("T1", tip, stale)
    assert not res.ok and res.stage == "main_moved"
    assert g.head() == moved
    assert "workgang/pre-T1" not in git(repo, "tag")
    # the swap itself refuses too, even past the early check
    res = g.advance_main(tip, stale, "x")
    assert res.stage == "main_moved" and g.head() == moved


def test_land_takes_the_validated_sha_not_the_branch_tip(repo, tmp_path):
    g, wt, validated = _setup(repo, tmp_path)
    _commit(wt, "late.txt", "late\n", "not validated")
    res = g.land("T1", validated, g.head())
    assert res.ok and g.head() == validated
    assert not (repo / "late.txt").exists()


def test_land_keeps_uncommitted_edits_and_refuses_overlaps(repo, tmp_path):
    g, wt, _ = _setup(repo, tmp_path)
    tip = _commit(wt, "README.md", "theirs\n", "edit readme")
    old = g.head()
    (repo / "README.md").write_text("mine\n")
    res = g.land("T1", tip, old)
    assert not res.ok and res.stage == "checkout" and "- README.md" in res.output
    assert g.head() == old and (repo / "README.md").read_text() == "mine\n"
    # an untracked file the landing would create is an overlap too
    git(repo, "checkout", "--", "README.md")
    (repo / "feature.txt").write_text("untracked\n")
    res = g.land("T1", tip, old)
    assert res.stage == "checkout" and "- feature.txt" in res.output
    (repo / "feature.txt").unlink()
    # edits elsewhere, staged or not, survive the landing
    (repo / "notes.txt").write_text("n\n")
    _commit(repo, "keep.txt", "k\n", "keep")
    old = g.head()
    g.rebase_onto_main("T1", old)
    tip = g.worktree_head("T1")
    (repo / "keep.txt").write_text("edited\n")
    res = g.land("T1", tip, old)
    assert res.ok and res.checkout_synced
    assert (repo / "keep.txt").read_text() == "edited\n" and (repo / "notes.txt").exists()
    assert (repo / "README.md").read_text() == "theirs\n"
    assert set(g.dirty_paths()) == {"keep.txt", "notes.txt"}


def test_push_branch_uses_an_explicit_lease(repo, tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    g, wt, tip = _setup(repo, tmp_path)
    late = _commit(wt, "late.txt", "late\n", "not validated")
    assert g.push_branch("T1", "origin", tip).ok
    assert git(origin, "rev-parse", "workgang/T1") == tip          # the validated SHA, not the tip
    assert g.push_branch("T1", "origin", late).ok                  # our own earlier push is fine
    # someone else pushes to the branch: the next push is refused as a policy failure
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", "-b", "workgang/T1", str(origin), str(other))
    git(other, "config", "user.email", "o@example.com")
    git(other, "config", "user.name", "O")
    _commit(other, "theirs.txt", "t\n", "theirs")
    git(other, "push", "-q", "origin", "workgang/T1")
    res = g.push_branch("T1", "origin", tip)
    assert not res.ok and res.stage == "push_lease"
    assert git(origin, "log", "-1", "--format=%s", "workgang/T1") == "theirs"   # their commit survives


def test_sync_main_fast_forwards_with_a_swap_and_keeps_edits(repo, tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "origin", "main")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(origin), str(other))
    git(other, "config", "user.email", "o@example.com")
    git(other, "config", "user.name", "O")
    remote_tip = _commit(other, "merged.txt", "m\n", "merged on github")
    git(other, "push", "-q", "origin", "main")
    g = Git(repo, worktree_root=tmp_path / "wt")
    (repo / "README.md").write_text("mine\n")
    ok, why = g.sync_main("origin")
    assert ok, why
    assert g.head() == remote_tip and (repo / "merged.txt").exists()
    assert (repo / "README.md").read_text() == "mine\n"


def _stale(lock):
    lock.write_text("")
    old = time.time() - 60
    os.utime(lock, (old, old))


def test_a_killed_gits_stale_lock_in_a_task_worktree_is_cleared_once(repo, tmp_path):
    """T91: a git killed in a task worktree leaves index.lock behind; the next call removes it and retries."""
    g, wt, _tip = _setup(repo, tmp_path)
    gitdir = Path(git(wt, "rev-parse", "--absolute-git-dir"))
    lock = gitdir / "index.lock"
    _stale(lock)
    (wt / "more.txt").write_text("m\n")
    g.run("add", "-A", cwd=wt)
    assert not lock.exists()
    # a fresh lock may belong to a live git: left alone
    lock.write_text("")
    with pytest.raises(GitError):
        g.run("add", "-A", cwd=wt)
    assert lock.exists()


def test_the_primary_checkouts_lock_is_never_removed(repo, tmp_path):
    g, _wt, _tip = _setup(repo, tmp_path)
    lock = repo / ".git" / "index.lock"
    _stale(lock)
    (repo / "x.txt").write_text("x\n")
    with pytest.raises(GitError):
        g.run("add", "x.txt")
    assert lock.exists()
    lock.unlink()


def test_a_killed_rebase_is_aborted_and_raised_not_reported_as_a_conflict(repo, tmp_path, monkeypatch):
    g, wt, _tip = _setup(repo, tmp_path)
    _commit(repo, "other.txt", "o\n", "main moved")
    gitdir = Path(git(wt, "rev-parse", "--absolute-git-dir"))
    real = Git.run

    def run(self, *args, **kw):
        if args[:1] == ("rebase",) and args[1:2] != ("--abort",):
            _stale(gitdir / "index.lock")
            return subprocess.CompletedProcess(["git", *args], 137, "", "")
        return real(self, *args, **kw)

    monkeypatch.setattr(Git, "run", run)
    with pytest.raises(GitError, match="was killed") as e:
        g.rebase_onto_main("T1")
    assert not (gitdir / "index.lock").exists()
    assert merge.is_transient(e.value)


def test_hooks_path_is_absolute_and_never_inside_the_worktree_root(repo, tmp_path):
    from workgang.gitops import NO_HOOKS
    g = Git(repo, worktree_root=tmp_path / "wt")
    assert g.hooks_path() == (repo / ".git" / "hooks").resolve().as_posix()      # git's default when unset
    git(repo, "config", "core.hooksPath", ".husky/_")
    assert g.hooks_path() == (repo / ".husky" / "_").resolve().as_posix()         # relative: the primary checkout's
    git(repo, "config", "core.hooksPath", (tmp_path / "wt" / "T1" / "hooks").as_posix())
    assert g.hooks_path() == NO_HOOKS                                             # inside a task worktree: none
    git(repo, "config", "core.hooksPath", (tmp_path / "shared-hooks").as_posix())
    assert g.hooks_path() == (tmp_path / "shared-hooks").resolve().as_posix()
