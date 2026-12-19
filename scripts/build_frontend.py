#!/usr/bin/env python3
"""Install and build the Workgang web UI: first-time setup, and every upgrade after a `git pull`.

    python scripts/build_frontend.py              # install and build whatever is out of date
    python scripts/build_frontend.py --check      # change nothing; exit 1 if the UI is out of date
    python scripts/build_frontend.py --force      # reinstall the dependencies and rebuild
    python scripts/build_frontend.py --typecheck  # also run the type check that CI runs

Needs Node.js 20.19+ and npm on PATH. Standard library only, so any Python 3.11+ runs it.

What it does:
  1. `npm ci` (exact versions from package-lock.json; `npm install` if there is no lock file) when
     `frontend/node_modules` is missing or package.json / package-lock.json changed since the last install.
  2. `npm run build` into `src/workgang/static/` when the UI sources, config or dependencies changed since the last
     build, or when `index.html` is missing there.
  3. Checks that `index.html` and every asset it names exist.

Both steps are skipped when nothing changed, so running it after every `git pull` is cheap. It remembers what it built
in `frontend/node_modules/.workgang/` (git-ignored, and not shipped in the wheel). It does not touch Python packages:
after an upgrade that changed `pyproject.toml`, also run `pip install -e .`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

MIN_NODE_MAJOR = 20
ROOT = Path(__file__).resolve().parent.parent
# The build writes `index.html`, `assets/` and the contents of `frontend/public/` (manifest, icons);
# `.gitkeep` and `fallback.html` in that folder are tracked placeholders.
PLACEHOLDERS = (".gitkeep", "fallback.html")


@dataclass(frozen=True)
class Layout:
    root: Path = ROOT

    @property
    def frontend(self) -> Path:
        return self.root / "frontend"

    @property
    def static(self) -> Path:
        return self.root / "src" / "workgang" / "static"

    @property
    def node_modules(self) -> Path:
        return self.frontend / "node_modules"

    @property
    def install_stamp(self) -> Path:
        return self.node_modules / ".workgang" / "install.json"

    @property
    def build_stamp(self) -> Path:
        return self.node_modules / ".workgang" / "build.json"


@dataclass
class Plan:
    install: list[str] = field(default_factory=list)   # reasons to install; empty means skip
    build: list[str] = field(default_factory=list)     # reasons to build; empty means skip

    @property
    def stale(self) -> bool:
        return bool(self.install or self.build)


# ---- what is out of date ---------------------------------------------------------------------------------------------


def _digest(files: list[Path], base: Path) -> str:
    """Hash names and contents. Line endings are normalised so a CRLF checkout does not look like a change."""
    h = hashlib.sha256()
    for path in sorted(files, key=lambda p: p.relative_to(base).as_posix()):
        h.update(path.relative_to(base).as_posix().encode())
        h.update(b"\0")
        h.update(path.read_bytes().replace(b"\r\n", b"\n"))
        h.update(b"\0")
    return h.hexdigest()


def install_digest(lay: Layout) -> str:
    names = ("package.json", "package-lock.json")
    return _digest([lay.frontend / n for n in names if (lay.frontend / n).is_file()], lay.frontend)


def build_digest(lay: Layout) -> str:
    names = ("package.json", "package-lock.json", "index.html", "tsconfig.json", "vite.config.ts")
    files = [lay.frontend / n for n in names if (lay.frontend / n).is_file()]
    files += [p for p in (lay.frontend / "src").rglob("*") if p.is_file()]
    if (lay.frontend / "public").is_dir():     # copied as is: manifest and icons (T106)
        files += [p for p in (lay.frontend / "public").rglob("*") if p.is_file()]
    return _digest(files, lay.frontend)


def _read_stamp(path: Path) -> str | None:
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("digest")
    except (OSError, ValueError, AttributeError):
        return None


def _write_stamp(path: Path, digest: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"digest": digest}), encoding="utf-8", newline="\n")


def make_plan(lay: Layout, force: bool = False) -> Plan:
    plan = Plan()
    if force:
        plan.install.append("--force")
    if not lay.node_modules.is_dir():
        plan.install.append("frontend/node_modules is missing")
    elif _read_stamp(lay.install_stamp) is None:
        plan.install.append("no record of an install by this script")
    elif _read_stamp(lay.install_stamp) != install_digest(lay):
        plan.install.append("package.json or package-lock.json changed since the last install")

    if plan.install:
        plan.build.append("the dependencies are being reinstalled")
    if not (lay.static / "index.html").is_file():
        plan.build.append("src/workgang/static/index.html is missing")
    elif _read_stamp(lay.build_stamp) is None:
        plan.build.append("no record of a build by this script")
    elif _read_stamp(lay.build_stamp) != build_digest(lay):
        plan.build.append("the UI sources or config changed since the last build")
    return plan


# ---- doing it --------------------------------------------------------------------------------------------------------


def run(cmd: list[str], cwd: Path) -> None:
    print(f"$ {' '.join(Path(cmd[0]).name if i == 0 else c for i, c in enumerate(cmd))}   (in {cwd})", flush=True)
    subprocess.run(cmd, cwd=cwd, check=True)


def find_npm() -> str:
    """The npm executable, or SystemExit with what to install. Windows resolves this to npm.cmd."""
    node, npm = shutil.which("node"), shutil.which("npm")
    if not node or not npm:
        raise SystemExit("Node.js and npm are needed to build the UI (https://nodejs.org). Not found on PATH: "
                         + ", ".join(n for n, p in (("node", node), ("npm", npm)) if not p))
    out = subprocess.run([node, "--version"], capture_output=True, text=True, check=False).stdout.strip()
    m = re.match(r"v(\d+)\.", out)
    if not m or int(m.group(1)) < MIN_NODE_MAJOR:
        raise SystemExit(f"Node.js {MIN_NODE_MAJOR}+ is needed to build the UI; found {out or 'an unreadable version'}.")
    return npm


def verify_output(lay: Layout) -> tuple[list[str], list[str]]:
    """(errors, warnings) about the built UI: index.html and every asset it names must exist."""
    errors: list[str] = []
    warnings: list[str] = []
    index = lay.static / "index.html"
    if not index.is_file():
        return ["the build did not write src/workgang/static/index.html"], warnings
    for ref in re.findall(r'(?:src|href)="/(assets/[^"]+)"', index.read_text(encoding="utf-8")):
        if not (lay.static / ref).is_file():
            errors.append(f"index.html names {ref}, which is missing")
    for name in PLACEHOLDERS:
        if not (lay.static / name).is_file():
            warnings.append(f"tracked placeholder src/workgang/static/{name} is missing (git checkout -- it)")
    return errors, warnings


def main(argv: list[str] | None = None, layout: Layout | None = None, npm: str | None = None) -> int:
    ap = argparse.ArgumentParser(description="Install and build the Workgang web UI (first time and upgrades).")
    ap.add_argument("--check", action="store_true", help="change nothing; exit 1 if the UI is out of date")
    ap.add_argument("--force", action="store_true", help="reinstall the dependencies and rebuild")
    ap.add_argument("--typecheck", action="store_true", help="also run `npm run typecheck`, as CI does")
    args = ap.parse_args(argv)
    lay = layout or Layout()

    if not (lay.frontend / "package.json").is_file():
        print(f"No frontend/package.json under {lay.root}: run this from a Workgang checkout.", file=sys.stderr)
        return 1
    plan = make_plan(lay, args.force)

    if args.check:
        if not plan.stale:
            print("The UI is up to date.")
            return 0
        for reason in dict.fromkeys(plan.install + plan.build):
            print(f"out of date: {reason}")
        return 1

    try:
        npm = npm or find_npm()
        if plan.install:
            print("Installing dependencies: " + "; ".join(plan.install))
            lay.install_stamp.unlink(missing_ok=True)
            lay.build_stamp.unlink(missing_ok=True)
            has_lock = (lay.frontend / "package-lock.json").is_file()
            run([npm, "ci" if has_lock else "install"], lay.frontend)
            _write_stamp(lay.install_stamp, install_digest(lay))
        if args.typecheck:
            run([npm, "run", "typecheck"], lay.frontend)
        if plan.build:
            print("Building the UI: " + "; ".join(plan.build))
            lay.build_stamp.unlink(missing_ok=True)
            run([npm, "run", "build"], lay.frontend)
            errors, warnings = verify_output(lay)
            for w in warnings:
                print(f"warning: {w}")
            if errors:
                for e in errors:
                    print(f"error: {e}", file=sys.stderr)
                return 1
            _write_stamp(lay.build_stamp, build_digest(lay))
    except subprocess.CalledProcessError as exc:
        print(f"\nFailed: {' '.join(str(c) for c in exc.cmd)} (exit {exc.returncode}).", file=sys.stderr)
        if exc.cmd[1:2] == ["ci"]:
            print("`npm ci` needs package-lock.json to match package.json. After editing package.json, run "
                  "`npm install` in frontend/ and commit the new lock file.", file=sys.stderr)
        return 1
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 1

    if not (plan.install or plan.build or args.typecheck):
        print("The UI is up to date; nothing to do. (--force rebuilds anyway.)")
    else:
        print("\nDone. Start Workgang with `workgang serve`. After an upgrade that changed pyproject.toml, also run "
              "`pip install -e .`.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
