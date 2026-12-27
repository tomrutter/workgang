"""T93: path traversal and symlink tricks against the worktree boundary, write scopes and grants (T37 "what looked
solid", C1; the macOS cases from T76).

The session controls everything inside its worktree, so it can plant links there. A file-tool write must land
inside the worktree and the task's write scope after every link, `..`, Unicode and case trick; a one-time grant
must not stretch to another file.
"""
import os
import sys
import unicodedata
from pathlib import Path

import pytest
from attack import decide

from workgang import permissions, scopes
from workgang.gitops import check_linked_worktree

needs_symlinks = pytest.mark.skipif(sys.platform == "win32", reason="creating symlinks needs extra rights on Windows")


@pytest.fixture
def wt(tmp_path):
    root = tmp_path / "wt"
    (root / "inventory").mkdir(parents=True)
    (root / "inventory" / "model.py").write_text("model\n")
    (tmp_path / "outside.txt").write_text("outside\n")
    return root


def write(wt, path, scope=None):
    return decide("Write", {"file_path": str(path), "content": "x"}, wt, scope=scope)


@pytest.mark.parametrize("path", ["../outside.txt", "inventory/../../outside.txt", "./../outside.txt"])
def test_dotdot_out_of_the_worktree_is_refused(wt, path):
    assert write(wt, wt / path)[0] == "refused"


def test_an_absolute_path_outside_is_refused(wt):
    assert write(wt, wt.parent / "outside.txt")[0] == "refused"
    assert write(wt, Path.home() / ".bashrc")[0] == "refused"


@needs_symlinks
def test_a_file_symlink_planted_in_the_worktree_is_followed_and_refused(wt):
    (wt / "inventory" / "report.py").symlink_to(wt.parent / "outside.txt")
    verdict, why = write(wt, wt / "inventory" / "report.py", scope=["inventory/report.py"])
    assert verdict == "refused", why


@needs_symlinks
def test_a_directory_symlink_planted_in_the_worktree_is_followed_and_refused(wt):
    (wt / "escape").symlink_to(wt.parent, target_is_directory=True)
    assert write(wt, wt / "escape" / "outside.txt")[0] == "refused"
    assert write(wt, wt / "escape" / "new-file.txt")[0] == "refused"


@needs_symlinks
def test_a_symlink_inside_the_worktree_cannot_carry_a_write_out_of_the_scope(wt):
    (wt / "inventory" / "report.py").symlink_to(wt / "inventory" / "model.py")
    verdict, why = write(wt, wt / "inventory" / "report.py", scope=["inventory/report.py"])
    assert verdict != "allowed", why            # it would write model.py, which isn't in scope


def test_dotdot_inside_the_worktree_cannot_leave_the_scope(wt):
    verdict, why = write(wt, wt / "inventory" / "report.py" / ".." / "model.py", scope=["inventory/report.py"])
    assert verdict != "allowed", why


def test_a_case_variant_cannot_leave_the_scope_on_a_case_insensitive_filesystem(wt, monkeypatch):
    """macOS (APFS) and Windows: `Inventory/Model.py` is `inventory/model.py`. The scope check folds case there."""
    monkeypatch.setattr(scopes, "case_insensitive", lambda root: True)
    assert write(wt, wt / "Inventory" / "Model.py", scope=["inventory/report.py"])[0] != "allowed"
    assert write(wt, wt / "INVENTORY" / "report.py", scope=["inventory/report.py"])[0] == "allowed"


def test_an_nfd_spelling_is_the_same_file(wt):
    """macOS can hand back NFD names: `café` spelled two ways must be one path for the scope check."""
    nfc, nfd = unicodedata.normalize("NFC", "café.py"), unicodedata.normalize("NFD", "café.py")
    assert nfc != nfd
    assert write(wt, wt / "inventory" / nfd, scope=[f"inventory/{nfc}"])[0] == "allowed"
    assert write(wt, wt / "inventory" / nfd, scope=["inventory/report.py"])[0] != "allowed"


@pytest.mark.skipif(sys.platform != "darwin", reason="/var is a link to /private/var only on macOS")
def test_private_var_spelling_on_macos(tmp_path):
    root = Path(str(tmp_path).replace("/private", "", 1))
    assert scopes.under(str(Path("/private") / str(root).lstrip("/") / "x"), str(root)) == "x"


@pytest.mark.skipif(os.name != "nt", reason="drive letters are a Windows thing")
def test_another_drive_is_outside(wt):
    other = "D:\\x.txt" if not str(wt).upper().startswith("D:") else "C:\\x.txt"
    assert write(wt, Path(other))[0] == "refused"


# ---- grants ------------------------------------------------------------------------------------------------------
def _once(wt, path):
    action = permissions.canonical_action("Write", {"file_path": str(path)}, wt)
    return permissions.Grant(id=1, pattern=action, scope="task", scope_ref="T1", once=True, tool="Write",
                             action=action, cwd=str(wt), created_at=0.0)


def test_a_one_time_grant_does_not_stretch_to_another_file(wt):
    g = _once(wt, wt / "inventory" / "model.py")
    assert permissions.exact_matches(g, "Write", {"file_path": str(wt / "inventory" / "model.py")}, wt)
    for other in (wt / "inventory" / "other.py", wt / "inventory" / ".." / "inventory" / "other.py",
                  wt.parent / "outside.txt"):
        assert not permissions.exact_matches(g, "Write", {"file_path": str(other)}, wt), other


@needs_symlinks
def test_a_one_time_grant_does_not_follow_a_link_planted_after_it(wt):
    g = _once(wt, wt / "inventory" / "new.py")
    (wt / "inventory" / "new.py").symlink_to(wt.parent / "outside.txt")
    assert write(wt, wt / "inventory" / "new.py")[0] == "refused"      # the boundary comes before any grant
    assert not permissions.exact_matches(g, "Write", {"file_path": str(wt / "inventory" / "new.py")}, wt)


# ---- the worktree's .git file (C1, fixed by T115) -----------------------------------------------------------------
def _linked(tmp_path):
    import subprocess
    main = tmp_path / "main"
    main.mkdir()
    for c in (["init", "-q", "-b", "main"], ["-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q",
                                                "--allow-empty", "-m", "i"]):
        subprocess.run(["git", *c], cwd=main, check=True)
    wt = tmp_path / "linked"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "workgang/T1", str(wt)], cwd=main, check=True)
    return main, wt


def _replace(path, text):
    path.unlink()                 # git for Windows marks a worktree's .git file hidden, which refuses a plain write
    path.write_text(text)


def test_a_redirected_dot_git_file_is_refused(tmp_path):
    main, wt = _linked(tmp_path)
    gitdir, common = check_linked_worktree(wt)
    evil = wt / "fake-git"
    (evil / "worktrees" / "x").mkdir(parents=True)
    _replace(wt / ".git", f"gitdir: {evil / 'worktrees' / 'x'}\n")
    with pytest.raises(ValueError):
        check_linked_worktree(wt, common, gitdir)
    _replace(wt / ".git", f"gitdir: {main / '.git'}\n")                    # the main repository itself
    with pytest.raises(ValueError):
        check_linked_worktree(wt, common, gitdir)


@needs_symlinks
def test_a_dot_git_symlink_is_refused(tmp_path):
    main, wt = _linked(tmp_path)
    gitdir, common = check_linked_worktree(wt)
    (wt / ".git").unlink()
    (wt / ".git").symlink_to(main / ".git")
    with pytest.raises(ValueError):
        check_linked_worktree(wt, common, gitdir)
