"""scripts/build_frontend.py: what counts as out of date, what it runs, and that it never builds on a failed install.

No Node is needed: `run` is replaced by a fake that records each command and writes what npm would have written.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "build_frontend.py"
VITE_CONFIG = Path(__file__).resolve().parent.parent / "frontend" / "vite.config.ts"

_spec = importlib.util.spec_from_file_location("build_frontend", SCRIPT)
assert _spec and _spec.loader
bf = importlib.util.module_from_spec(_spec)
sys.modules["build_frontend"] = bf   # dataclasses look the module up by name
_spec.loader.exec_module(bf)


@pytest.fixture()
def lay(tmp_path: Path) -> "bf.Layout":
    fe = tmp_path / "frontend"
    (fe / "src").mkdir(parents=True)
    (fe / "package.json").write_text('{"name": "x"}\n', encoding="utf-8")
    (fe / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
    for name in ("index.html", "tsconfig.json", "vite.config.ts"):
        (fe / name).write_text(f"// {name}\n", encoding="utf-8")
    (fe / "src" / "main.tsx").write_text("console.log(1)\n", encoding="utf-8")
    static = tmp_path / "src" / "workgang" / "static"
    static.mkdir(parents=True)
    (static / ".gitkeep").write_text("", encoding="utf-8")
    (static / "fallback.html").write_text("<h1>fallback</h1>", encoding="utf-8")
    return bf.Layout(tmp_path)


class FakeNpm:
    """Stands in for `run`: records the npm arguments and writes what a real install or build would write."""

    def __init__(self, lay: "bf.Layout", fail_on: str | None = None) -> None:
        self.lay, self.fail_on, self.calls = lay, fail_on, []

    def __call__(self, cmd: list[str], cwd: Path) -> None:
        args = cmd[1:]
        self.calls.append(" ".join(args))
        if self.fail_on and args[0] == self.fail_on:
            raise subprocess.CalledProcessError(1, cmd)
        if args[0] in ("ci", "install"):
            self.lay.node_modules.mkdir(exist_ok=True)
        elif args == ["run", "build"]:
            (self.lay.static / "assets").mkdir(exist_ok=True)
            (self.lay.static / "assets" / "index-abc.js").write_text("//", encoding="utf-8")
            (self.lay.static / "index.html").write_text(
                '<script type="module" src="/assets/index-abc.js"></script>', encoding="utf-8")


def go(lay: "bf.Layout", monkeypatch: pytest.MonkeyPatch, *argv: str, fail_on: str | None = None) -> tuple[int, FakeNpm]:
    fake = FakeNpm(lay, fail_on)
    monkeypatch.setattr(bf, "run", fake)
    return bf.main(list(argv), layout=lay, npm="npm"), fake


def test_first_run_installs_then_builds(lay, monkeypatch) -> None:
    code, fake = go(lay, monkeypatch)
    assert code == 0
    assert fake.calls == ["ci", "run build"]
    assert (lay.static / "index.html").is_file()
    assert (lay.static / ".gitkeep").is_file() and (lay.static / "fallback.html").is_file()


def test_second_run_does_nothing(lay, monkeypatch) -> None:
    go(lay, monkeypatch)
    code, fake = go(lay, monkeypatch)
    assert code == 0 and fake.calls == []
    assert go(lay, monkeypatch, "--check")[0] == 0


def test_changed_source_rebuilds_without_reinstalling(lay, monkeypatch) -> None:
    go(lay, monkeypatch)
    (lay.frontend / "src" / "main.tsx").write_text("console.log(2)\n", encoding="utf-8")
    assert go(lay, monkeypatch, "--check")[0] == 1
    code, fake = go(lay, monkeypatch)
    assert code == 0 and fake.calls == ["run build"]


def test_new_source_file_is_noticed(lay, monkeypatch) -> None:
    go(lay, monkeypatch)
    (lay.frontend / "src" / "views").mkdir()
    (lay.frontend / "src" / "views" / "Overview.tsx").write_text("export {}\n", encoding="utf-8")
    assert bf.make_plan(lay).build == ["the UI sources or config changed since the last build"]


def test_changed_lock_file_reinstalls_and_rebuilds(lay, monkeypatch) -> None:
    go(lay, monkeypatch)
    (lay.frontend / "package-lock.json").write_text('{"lockfileVersion": 3, "x": 1}\n', encoding="utf-8")
    code, fake = go(lay, monkeypatch)
    assert code == 0 and fake.calls == ["ci", "run build"]


def test_missing_index_html_rebuilds(lay, monkeypatch) -> None:
    go(lay, monkeypatch)
    (lay.static / "index.html").unlink()
    code, fake = go(lay, monkeypatch)
    assert code == 0 and fake.calls == ["run build"]


def test_force_reinstalls_and_rebuilds(lay, monkeypatch) -> None:
    go(lay, monkeypatch)
    code, fake = go(lay, monkeypatch, "--force")
    assert code == 0 and fake.calls == ["ci", "run build"]


def test_typecheck_runs_before_the_build_and_even_when_up_to_date(lay, monkeypatch) -> None:
    code, fake = go(lay, monkeypatch, "--typecheck")
    assert code == 0 and fake.calls == ["ci", "run typecheck", "run build"]
    code, fake = go(lay, monkeypatch, "--typecheck")
    assert code == 0 and fake.calls == ["run typecheck"]


def test_no_lock_file_falls_back_to_install(lay, monkeypatch) -> None:
    (lay.frontend / "package-lock.json").unlink()
    code, fake = go(lay, monkeypatch)
    assert code == 0 and fake.calls == ["install", "run build"]


def test_line_endings_do_not_count_as_a_change(lay, monkeypatch) -> None:
    main = lay.frontend / "src" / "main.tsx"
    main.write_bytes(b"line one\nline two\n")        # explicit bytes: write_text would already write CRLF on Windows
    go(lay, monkeypatch)
    main.write_bytes(b"line one\r\nline two\r\n")
    assert go(lay, monkeypatch, "--check")[0] == 0
    main.write_bytes(b"line one\r\nline 2\r\n")
    assert go(lay, monkeypatch, "--check")[0] == 1


def test_check_changes_nothing(lay, monkeypatch) -> None:
    code, fake = go(lay, monkeypatch, "--check")
    assert code == 1 and fake.calls == []
    assert not lay.node_modules.exists() and not (lay.static / "index.html").exists()


def test_failed_install_leaves_no_record_and_does_not_build(lay, monkeypatch, capsys) -> None:
    code, fake = go(lay, monkeypatch, fail_on="ci")
    assert code == 1 and fake.calls == ["ci"]
    assert "package-lock.json" in capsys.readouterr().err
    assert not lay.install_stamp.exists()
    assert go(lay, monkeypatch, "--check")[0] == 1


def test_failed_build_leaves_no_build_record(lay, monkeypatch) -> None:
    code, _ = go(lay, monkeypatch, fail_on="run")
    assert code == 1
    assert lay.install_stamp.exists() and not lay.build_stamp.exists()
    code, fake = go(lay, monkeypatch)
    assert code == 0 and fake.calls == ["run build"]    # the install is kept, only the build is redone


def test_build_that_leaves_a_missing_asset_is_an_error(lay, monkeypatch, capsys) -> None:
    class BadBuild(FakeNpm):
        def __call__(self, cmd, cwd):
            super().__call__(cmd, cwd)
            if cmd[1:] == ["run", "build"]:
                (self.lay.static / "assets" / "index-abc.js").unlink()
    fake = BadBuild(lay)
    monkeypatch.setattr(bf, "run", fake)
    assert bf.main([], layout=lay, npm="npm") == 1
    assert "index-abc.js" in capsys.readouterr().err
    assert not lay.build_stamp.exists()


def test_missing_placeholder_is_only_a_warning(lay, monkeypatch, capsys) -> None:
    (lay.static / "fallback.html").unlink()
    code, _ = go(lay, monkeypatch)
    assert code == 0
    assert "fallback.html" in capsys.readouterr().out


def test_not_a_workgang_checkout(tmp_path, monkeypatch, capsys) -> None:
    assert bf.main([], layout=bf.Layout(tmp_path), npm="npm") == 1
    assert "package.json" in capsys.readouterr().err


def test_vite_does_not_empty_the_static_folder() -> None:
    """The build must not delete the tracked placeholders there (.gitkeep, fallback.html): it cleans only its own output."""
    text = VITE_CONFIG.read_text(encoding="utf-8")
    assert "emptyOutDir: false" in text and "emptyOutDir: true" not in text
