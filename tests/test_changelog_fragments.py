"""Changelog fragments in changelog.d/ are valid towncrier fragments and render (changelog.d/README.md)."""
import re
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _types():
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["towncrier"]
    return [t["directory"] for t in cfg["type"]]


def test_every_fragment_has_a_known_type_and_text():
    types = _types()
    name = re.compile(r"^(\+?[A-Za-z0-9][A-Za-z0-9_.-]*?)\.(" + "|".join(types) + r")(\.\d+)?\.md$")
    bad = []
    for p in sorted((ROOT / "changelog.d").iterdir()):
        if p.name == "README.md":
            continue
        if not name.match(p.name):
            bad.append(f"{p.name}: name it <task>.<type>.md with type one of {', '.join(types)}")
        elif not p.read_text(encoding="utf-8").strip():
            bad.append(f"{p.name}: empty")
    assert bad == []


def test_changelog_keeps_the_towncrier_marker():
    assert "<!-- towncrier release notes start -->" in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def test_towncrier_renders_a_draft():
    pytest.importorskip("towncrier")
    r = subprocess.run([sys.executable, "-m", "towncrier", "build", "--draft", "--version", "9.9.9"], cwd=ROOT,
                       capture_output=True, text=True, encoding="utf-8", check=False,
                       env={**os.environ, "PYTHONIOENCODING": "utf-8"})   # Windows consoles default to cp1252
    assert r.returncode == 0, r.stderr
    assert "## [9.9.9] - " in r.stdout
