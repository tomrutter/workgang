"""Changelog fragments: one file per change in ``changelog.d/``, merged into CHANGELOG.md at release time.

    python scripts/changelog.py check              # every fragment is well named and not empty
    python scripts/changelog.py preview            # print the next release section
    python scripts/changelog.py release 0.3.0      # write it into CHANGELOG.md and delete the fragments

See changelog.d/README.md for the naming rule.
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TYPES = ("added", "changed", "deprecated", "removed", "fixed", "security")
HEADINGS = {t: t.capitalize() for t in TYPES}
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.(" + "|".join(TYPES) + r")\.md$")
UNRELEASED = re.compile(r"^## \[Unreleased\][^\n]*\n(.*?)(?=^## \[)", re.M | re.S)


def fragments(root: Path = ROOT) -> list[Path]:
    d = root / "changelog.d"
    return sorted(p for p in d.glob("*.md") if p.name.lower() != "readme.md") if d.is_dir() else []


def check(root: Path = ROOT) -> list[str]:
    """Problems with the fragments, as messages (empty when all is well)."""
    out = []
    for p in fragments(root):
        if not NAME.match(p.name):
            out.append(f"{p.name}: name it <name>.<type>.md, with type one of {', '.join(TYPES)}")
        elif not p.read_text(encoding="utf-8").strip():
            out.append(f"{p.name}: empty")
    return out


def _parse_sections(body: str) -> dict[str, list[str]]:
    """The ``### Heading`` blocks of a changelog section, as lists of non-empty entry text, keyed by type."""
    found: dict[str, list[str]] = {}
    cur = None
    buf: list[str] = []
    for line in body.splitlines() + ["### __end__"]:
        m = re.match(r"^### (\w+)", line)
        if m:
            if cur and "\n".join(buf).strip():
                found.setdefault(cur, []).append("\n".join(buf).strip())
            cur, buf = m.group(1).lower(), []
        elif cur:
            buf.append(line)
    return found


def collect(root: Path = ROOT) -> dict[str, list[str]]:
    """Unreleased entries already in CHANGELOG.md, then the fragments, grouped by type."""
    groups: dict[str, list[str]] = {}
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    m = UNRELEASED.search(text)
    if m:
        for kind, blocks in _parse_sections(m.group(1)).items():
            groups.setdefault(kind, []).extend(blocks)
    for p in fragments(root):
        kind = p.name.rsplit(".", 2)[-2]
        groups.setdefault(kind, []).append(p.read_text(encoding="utf-8").strip())
    return groups


def render(groups: dict[str, list[str]]) -> str:
    order = list(TYPES) + sorted(k for k in groups if k not in TYPES)
    parts = []
    for kind in order:
        if groups.get(kind):
            parts.append(f"### {HEADINGS.get(kind, kind.capitalize())}\n" + "\n".join(groups[kind]) + "\n")
    return "\n".join(parts)


def release(version: str, date: str | None = None, root: Path = ROOT) -> str:
    """Write ``## [version] - date`` with every unreleased entry, leave an empty Unreleased section, delete the
    fragments. Returns the new section."""
    problems = check(root)
    if problems:
        raise SystemExit("fix the fragments first:\n  " + "\n  ".join(problems))
    date = date or dt.date.today().isoformat()
    section = f"## [{version}] - {date}\n\n" + render(collect(root))
    path = root / "CHANGELOG.md"
    text = path.read_text(encoding="utf-8")
    if not UNRELEASED.search(text):
        raise SystemExit("CHANGELOG.md has no '## [Unreleased]' section followed by a version section")
    text = UNRELEASED.sub(lambda _m: "## [Unreleased]\n\n" + section + "\n", text, count=1)
    path.write_text(text, encoding="utf-8", newline="\n")
    for p in fragments(root):
        p.unlink()
    return section


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("preview")
    r = sub.add_parser("release")
    r.add_argument("version")
    r.add_argument("--date")
    a = ap.parse_args(argv)
    if a.cmd == "check":
        problems = check()
        print("\n".join(problems) or "ok")
        return 1 if problems else 0
    if a.cmd == "preview":
        print(render(collect()))
        return 0
    print(release(a.version, a.date))
    return 0


if __name__ == "__main__":
    sys.exit(main())
