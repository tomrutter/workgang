"""Changelog fragments (changelog.d/) and scripts/changelog.py."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("changelog_script", ROOT / "scripts" / "changelog.py")
changelog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(changelog)

BASE = """# Changelog

## [Unreleased]

### Added
- Old entry.

## [0.2.0] - 2026-12-17

### Added
- Earlier.
"""


def test_repository_fragments_are_well_formed():
    assert changelog.check() == []


def test_release_merges_unreleased_and_fragments(tmp_path):
    (tmp_path / "CHANGELOG.md").write_text(BASE, encoding="utf-8")
    d = tmp_path / "changelog.d"
    d.mkdir()
    (d / "README.md").write_text("ignored", encoding="utf-8")
    (d / "T10.fixed.md").write_text("- A fix.\n", encoding="utf-8")
    (d / "T46.added.md").write_text("- Metrics.\n", encoding="utf-8")
    section = changelog.release("0.3.0", "2026-12-20", root=tmp_path)
    text = (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8")
    assert text.index("## [Unreleased]") < text.index("## [0.3.0] - 2026-12-20") < text.index("## [0.2.0]")
    assert "### Added\n- Old entry.\n- Metrics.\n\n### Fixed\n- A fix.\n" in section
    assert text.count("- Earlier.") == 1
    assert [p.name for p in d.iterdir()] == ["README.md"]


def test_bad_fragment_names_are_reported(tmp_path):
    d = tmp_path / "changelog.d"
    d.mkdir()
    (d / "T1.misc.md").write_text("- x\n", encoding="utf-8")
    (d / "T2.added.md").write_text("  \n", encoding="utf-8")
    problems = changelog.check(tmp_path)
    assert len(problems) == 2 and "T1.misc.md" in problems[0] and "empty" in problems[1]
