"""Claude Code skills shipped with Workgang, and `workgang skills` to install them.

The skills live in a Claude Code plugin inside the package (``claude_plugin/``), so the same files serve
three ways: the repository's plugin marketplace (``.claude-plugin/marketplace.json``), ``claude
--plugin-dir``, and plain copies under a ``.claude/skills`` folder made by :func:`install`.

They teach an ordinary Claude Code session how to work with a Workgang-led project. They are not used by
the sessions Workgang runs for its own tasks, which are briefed by ``context.py``.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

PLUGIN_DIR = Path(__file__).parent / "claude_plugin"
SKILLS_DIR = PLUGIN_DIR / "skills"


def available() -> list[str]:
    """Names of the bundled skills."""
    return sorted(p.name for p in SKILLS_DIR.iterdir() if (p / "SKILL.md").is_file())


def target_dir(project: Path | None = None) -> Path:
    """Where skills are installed: ``<project>/.claude/skills`` or the user's ``~/.claude/skills``."""
    return (project / ".claude" / "skills") if project is not None else Path.home() / ".claude" / "skills"


def _files(skill: str) -> dict[str, str]:
    root = SKILLS_DIR / skill
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in sorted(root.rglob("*")) if p.is_file()}


@dataclass
class Result:
    skill: str
    path: Path
    action: str   # "installed", "updated", "unchanged", "skipped" (differs; needs --force)


def install(dest: Path, names: list[str] | None = None, force: bool = False) -> list[Result]:
    """Copy skills into ``dest/<skill>/``. A skill folder that differs from the bundled one is only
    replaced with ``force``, so local edits aren't lost."""
    names = names or available()
    unknown = sorted(set(names) - set(available()))
    if unknown:
        raise ValueError(f"unknown skill(s): {', '.join(unknown)}; available: {', '.join(available())}")
    out: list[Result] = []
    for name in names:
        files = _files(name)
        folder = dest / name
        if folder.exists():
            current = {p.relative_to(folder).as_posix(): p.read_text(encoding="utf-8", errors="replace")
                       for p in folder.rglob("*") if p.is_file()}
            if current == files:
                out.append(Result(name, folder, "unchanged"))
                continue
            if not force:
                out.append(Result(name, folder, "skipped"))
                continue
            for rel in set(current) - set(files):
                (folder / rel).unlink()
            action = "updated"
        else:
            action = "installed"
        for rel, text in files.items():
            p = folder / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")
        out.append(Result(name, folder, action))
    return out
