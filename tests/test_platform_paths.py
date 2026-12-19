"""Path handling that differs by filesystem (T76): symlinked folders, case-insensitive names, NFD vs NFC.

Every test runs on every OS. Case folding is simulated with ``WORKGANG_CASE_FOLD`` where the runner's filesystem
behaves the other way; the probe itself is checked against the real filesystem."""
import os
import sys
import unicodedata

import pytest

from workgang import permissions, scopes

NFD = unicodedata.normalize("NFD", "café")
NFC = unicodedata.normalize("NFC", "café")


@pytest.fixture
def ci(monkeypatch):
    monkeypatch.setenv("WORKGANG_CASE_FOLD", "1")


@pytest.fixture
def cs(monkeypatch):
    monkeypatch.setenv("WORKGANG_CASE_FOLD", "0")


def test_probe_matches_the_real_filesystem(tmp_path, monkeypatch):
    monkeypatch.delenv("WORKGANG_CASE_FOLD", raising=False)
    (tmp_path / "Probe.txt").write_text("x")
    expected = (tmp_path / "pROBE.TXT").exists()
    assert scopes.case_insensitive(tmp_path) is expected
    assert not scopes.case_insensitive(tmp_path / "missing")


# ---- case -------------------------------------------------------------------------------------------
def test_scope_ignores_case_only_on_a_case_insensitive_filesystem():
    assert scopes.in_scope("Src/App.py", ["src/**"], ci=True)
    assert not scopes.in_scope("Src/App.py", ["src/**"], ci=False)
    assert not scopes.in_scope("srcx/app.py", ["src/**"], ci=True)       # folding doesn't widen the pattern
    assert scopes.outside(["SRC/a.py", "lib/b.py"], ["src/**"], ci=True) == ["lib/b.py"]


def test_write_refusal_follows_the_filesystem(tmp_path, ci):
    root = tmp_path / "wt"
    (root / "src").mkdir(parents=True)
    ok, why = permissions.check("Write", {"file_path": str(root / "Src" / "app.py")}, ["Write"], root, ["src/**"])
    assert ok, why
    ok, why = permissions.check("Write", {"file_path": str(root / "lib" / "app.py")}, ["Write"], root, ["src/**"])
    assert not ok and "lib/app.py" in why


@pytest.mark.skipif(sys.platform == "win32", reason="Windows resolves Src to the real src folder (realpath), so a "
                    "case-sensitive filesystem can't be simulated there")
def test_write_refusal_on_a_case_sensitive_filesystem(tmp_path, cs):
    root = tmp_path / "wt"
    (root / "src").mkdir(parents=True)
    ok, why = permissions.check("Write", {"file_path": str(root / "Src" / "app.py")}, ["Write"], root, ["src/**"])
    assert not ok and "Src/app.py" in why


def test_one_time_grant_covers_the_same_file_however_spelt_and_only_it(tmp_path, ci):
    root = tmp_path / "wt"
    root.mkdir()
    a = permissions.canonical_action("Edit", {"file_path": str(root / "src" / "App.py")}, root)
    assert a == permissions.canonical_action("Edit", {"file_path": str(root / "SRC" / "app.py")}, root)
    assert a != permissions.canonical_action("Edit", {"file_path": str(root / "src" / "App2.py")}, root)


def test_one_time_grant_keeps_case_where_the_filesystem_does(tmp_path, cs):
    root = tmp_path / "wt"
    root.mkdir()
    assert permissions.canonical_action("Edit", {"file_path": str(root / "src" / "App.py")}, root) != \
        permissions.canonical_action("Edit", {"file_path": str(root / "src" / "app.py")}, root)


def test_allowlist_pattern_ignores_case_only_where_the_filesystem_does(tmp_path, monkeypatch):
    root = tmp_path / "wt"
    root.mkdir()
    args = {"file_path": str(root / "Docs" / "a.md")}
    monkeypatch.setenv("WORKGANG_CASE_FOLD", "1")
    assert permissions.matches("Edit(docs/*.md)", "Edit", args, root)
    monkeypatch.setenv("WORKGANG_CASE_FOLD", "0")
    assert not permissions.matches("Edit(docs/*.md)", "Edit", args, root)


def test_root_spelt_in_another_case_is_still_inside(tmp_path, ci):
    root = tmp_path / "Repo"
    root.mkdir()
    other = str(root).replace("Repo", "repo")
    assert scopes.relative(os.path.join(other, "src", "x.py"), str(root)) == "src/x.py"
    assert permissions.inside(os.path.join(other, "src", "x.py"), root)


# ---- Unicode form -------------------------------------------------------------------------------------
@pytest.mark.parametrize("fold", [True, False])
def test_nfd_and_nfc_names_are_one_name(fold):
    assert scopes.in_scope(f"docs/{NFD}.md", [f"docs/{NFC}.md"], ci=fold)
    assert scopes.in_scope(f"{NFC}/x.py", [f"{NFD}/**"], ci=fold)
    assert scopes.norm(f"./{NFD}/a") == f"{NFC}/a"


def test_nfd_path_from_the_filesystem_matches_an_nfc_scope(tmp_path, cs):
    root = tmp_path / "wt"
    root.mkdir()
    ok, why = permissions.check("Write", {"file_path": str(root / NFD / "menu.md")}, ["Write"], root, [f"{NFC}/**"])
    assert ok, why
    assert scopes.relative(str(root / NFD / "menu.md"), str(root)) == f"{NFC}/menu.md"


# ---- symlinked folders (macOS: /var -> /private/var, /tmp -> /private/tmp) ----------------------------------
@pytest.mark.skipif(sys.platform == "win32", reason="directory symlinks need extra privileges on Windows")
def test_a_path_through_a_symlinked_folder_is_inside_the_real_root(tmp_path, cs):
    real = tmp_path / "private" / "var" / "wt"
    (real / "src").mkdir(parents=True)
    link = tmp_path / "var"
    link.symlink_to(tmp_path / "private" / "var", target_is_directory=True)
    via_link = str(link / "wt" / "src" / "a.py")
    assert scopes.relative(via_link, str(real)) == "src/a.py"
    assert permissions.inside(via_link, real)
    ok, why = permissions.check("Write", {"file_path": via_link}, ["Write"], real, ["src/**"])
    assert ok, why
    # and the other way round: the worktree known by its symlinked name, the agent using the real one
    assert scopes.relative(str(real / "src" / "a.py"), str(link / "wt")) == "src/a.py"
    # grants and allowlist patterns see the same repo-relative path
    assert permissions.matches("Edit(src/*.py)", "Edit", {"file_path": via_link}, real)
    assert permissions.canonical_action("Edit", {"file_path": via_link}, real) == \
        permissions.canonical_action("Edit", {"file_path": str(real / "src" / "a.py")}, real)


@pytest.mark.skipif(sys.platform == "win32", reason="directory symlinks need extra privileges on Windows")
def test_a_symlink_out_of_the_worktree_is_outside(tmp_path, cs):
    root = tmp_path / "wt"
    root.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (root / "escape").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    assert not permissions.inside(str(root / "escape" / "x.py"), root)
    ok, why = permissions.check("Write", {"file_path": str(root / "escape" / "x.py")}, ["Write"], root, ["**"])
    assert not ok and "outside the task worktree" in why


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only: /tmp is a symlink to /private/tmp")
def test_macos_tmp_and_private_tmp_are_one_place(tmp_path):
    import tempfile
    base = tempfile.mkdtemp(dir="/tmp")
    try:
        assert scopes.relative(f"/private{base}/a.py", base) == "a.py"
        assert scopes.relative(f"{base}/a.py", f"/private{base}") == "a.py"
    finally:
        os.rmdir(base)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only: APFS is case-insensitive by default")
def test_macos_default_volume_is_detected_case_insensitive(tmp_path, monkeypatch):
    monkeypatch.delenv("WORKGANG_CASE_FOLD", raising=False)
    assert scopes.case_insensitive(tmp_path)
