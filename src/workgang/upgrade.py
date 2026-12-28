"""Versioned ``.workgang/`` file formats and ``workgang upgrade``.

Goal, plan and task files carry ``schema: <n>`` in their YAML front matter and ``config.toml`` carries a
top-level ``schema = <n>``. A file without one is schema 0, the format of Workgang 0.1.0.
:data:`workgang.specs.SCHEMA_VERSION` is the schema this Workgang writes and understands.

:data:`MIGRATIONS` is an ordered registry: entry *N* turns a schema-*N* file into a schema-*N+1* file.
Each migration's ``files`` function is pure: it takes a file's kind (``goal``, ``plan``, ``task`` or
``config``) and text, and returns the new text, without touching the disk. The upgrader then records
the new schema number in the file itself, so a migration only changes content. A migration can also
carry a ``db`` step for ``state.db``. The database has its own layout version, :data:`workgang.store.DB_VERSION`,
kept in SQLite's ``user_version`` and separate from the file schema: ``Store`` migrates an older database in
place when it opens it (backup first), and :func:`upgrade` runs the same migration.

:func:`upgrade` works out every change first, reports it, backs up ``.workgang/`` (``state.db``
included) into the git directory, writes the new files, validates that everything loads, and commits
the upgraded files on main in one commit. If anything fails after the backup, every file under
``.workgang/`` is restored from it byte for byte. See ``docs/compatibility.md``.
"""
from __future__ import annotations

import datetime as _dt
import difflib
import re
import shutil
import sqlite3
import tomllib
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import specs
from .specs import SCHEMA_VERSION, SchemaError
from .store import DB_VERSION, migrate_db, too_new_db_message

KINDS = ("goal", "plan", "task", "config")
# The Workgang release that wrote each old schema, for messages.
SCHEMA_RELEASES = {0: "Workgang 0.1.0", 1: "Workgang 0.2.0", 2: "Workgang 0.3.0"}

FileMigration = Callable[[str, str], str]   # (kind, text) -> text
DbMigration = Callable[[sqlite3.Connection], None]


class UpgradeError(RuntimeError):
    """The upgrade could not be done; nothing was changed (or everything was restored)."""


@dataclass(frozen=True)
class Migration:
    """One step, from ``from_schema`` to ``from_schema + 1``."""
    from_schema: int
    description: str
    files: FileMigration
    db: DbMigration | None = None

    @property
    def to_schema(self) -> int:
        return self.from_schema + 1


def _v0_to_v1(kind: str, text: str) -> str:
    # 0.1.0 -> schema 1: the formats are unchanged; the files only start recording their schema,
    # which the upgrader adds.
    return text


def _v1_to_v2(kind: str, text: str) -> str:
    # 0.2.0 -> schema 2: task files may now carry an optional `acceptance:` list (T14), `produces:`/`consumes:`
    # contracts (T26) and sizing keys with recorded `actual:` figures (T24). Nothing existing changes;
    # the bump makes Workgang 0.2.0 refuse files that may hold checks instead of silently dropping them.
    return text


MIGRATIONS: list[Migration] = [
    Migration(0, "record the format version (`schema: 1`) in goal, plan and task files and config.toml",
              _v0_to_v1),
    Migration(1, "task files may carry structured acceptance checks (`acceptance:`); existing content is unchanged",
              _v1_to_v2),
]


def check_registry(migrations: list[Migration], target: int | None = None) -> int:
    """Validate that migrations run 0 -> 1 -> ... in order, and return the schema they lead to."""
    for i, m in enumerate(migrations):
        if m.from_schema != i:
            raise ValueError(f"migration {i} starts at schema {m.from_schema}; migrations must be in order from 0")
    end = len(migrations)
    if target is not None and end != target:
        raise ValueError(f"migrations lead to schema {end} but SCHEMA_VERSION is {target}")
    return end


check_registry(MIGRATIONS, SCHEMA_VERSION)


# ==== reading and writing the schema marker ====================================================
def spec_files(repo: Path) -> list[tuple[Path, str]]:
    """Every versioned file under .workgang/, with its kind, in a stable order."""
    root = specs.workgang_dir(repo)
    out: list[tuple[Path, str]] = []
    if (root / "config.toml").is_file():
        out.append((root / "config.toml", "config"))
    out += [(f, "goal") for f in sorted((root / "goals").glob("*.md"))]
    out += [(f, "plan") for f in sorted((root / "plans").glob("*/plan.md"))]
    out += [(f, "task") for f in sorted((root / "plans").glob("*/tasks/*.md"))]
    return out


def read_schema(kind: str, text: str, where: str = "") -> int:
    """The schema a file's text records (0 when it records none)."""
    if kind == "config":
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as e:
            raise UpgradeError(f"{where}: not valid TOML: {e}") from None
        return specs.schema_of(data, where)
    try:
        meta, _ = specs.parse(text)
    except Exception as e:  # yaml.YAMLError and friends
        raise UpgradeError(f"{where}: front matter is not valid YAML: {e}") from None
    return specs.schema_of(meta if isinstance(meta, dict) else {}, where)


_MD_SCHEMA_LINE = re.compile(r"(?m)^schema[ \t]*:.*?(?=\r?$)")
_TOML_SCHEMA_LINE = re.compile(r"^(\s*schema\s*=\s*)([^#\r\n]*?)(\s*(?:#.*)?)$")


def set_schema(kind: str, text: str, value: int) -> str:
    """Record ``value`` as the file's schema, changing nothing else in the text."""
    nl = "\r\n" if "\r\n" in text else "\n"
    if kind == "config":
        lines = text.splitlines(keepends=True)
        first_table = next((i for i, ln in enumerate(lines) if ln.lstrip().startswith("[")), len(lines))
        for i in range(first_table):
            m = _TOML_SCHEMA_LINE.match(lines[i].rstrip("\r\n"))
            if m:
                ending = lines[i][len(lines[i].rstrip("\r\n")):]
                lines[i] = f"{m.group(1)}{value}{m.group(3)}{ending}"
                return "".join(lines)
        k = 0   # keep a leading comment block (the file's header) above the new key
        while k < first_table and lines[k].lstrip().startswith("#"):
            k += 1
        new = [f"schema = {value}{nl}"]
        if k:
            new.insert(0, nl)
        if k < len(lines) and lines[k].strip():
            new.append(nl)
        if k and not lines[k - 1].endswith("\n"):
            lines[k - 1] += nl
        return "".join(lines[:k] + new + lines[k:])
    m = specs.FM.match(text)
    if not m:
        return f"---{nl}schema: {value}{nl}---{nl}{nl}{text.lstrip()}"
    fm = m.group(1)
    if _MD_SCHEMA_LINE.search(fm):
        fm = _MD_SCHEMA_LINE.sub(f"schema: {value}", fm, count=1)
    else:
        fm = f"schema: {value}{nl}{fm}" if fm else f"schema: {value}"
    return text[:m.start(1)] + fm + text[m.end(1):]


# ==== the database =============================================================================
def _db_path(repo: Path) -> Path:
    return specs.workgang_dir(repo) / "state.db"


def db_version(repo: Path) -> int | None:
    """``state.db``'s ``user_version``, read without changing a byte on disk (None: no database)."""
    path = _db_path(repo)
    if not path.is_file():
        return None
    uri = "file:" + urllib.parse.quote(path.resolve().as_posix()) + "?immutable=1"
    con = sqlite3.connect(uri, uri=True)
    try:
        return int(con.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.DatabaseError as e:
        raise UpgradeError(f"{path}: cannot read the database: {e}") from None
    finally:
        con.close()


# ==== start-up check ===========================================================================
def startup_check(repo: Path) -> list[str]:
    """Called before Workgang starts on a project.

    Raises :class:`SchemaError` when any file (or the database) is newer than this Workgang
    understands; returns a warning naming ``workgang upgrade`` when some files are older.
    """
    repo = Path(repo)
    old: list[tuple[str, int]] = []
    for path, kind in spec_files(repo):
        where = path.relative_to(repo).as_posix()
        try:
            value = read_schema(kind, path.read_text(encoding="utf-8"), where)
        except UpgradeError:
            continue   # the normal loaders report broken files in their own words
        if value > SCHEMA_VERSION:
            raise SchemaError(specs.too_new_message(where, value))
        if value < SCHEMA_VERSION:
            old.append((where, value))
    try:
        dbv = db_version(repo)
    except UpgradeError:
        dbv = None
    if dbv is not None and dbv > DB_VERSION:
        raise SchemaError(too_new_db_message(".workgang/state.db", dbv))
    if not old:
        return []
    oldest = min(v for _, v in old)
    names = ", ".join(w for w, _ in old[:3]) + (f" and {len(old) - 3} more" if len(old) > 3 else "")
    made_by = f", written by {SCHEMA_RELEASES[oldest]}" if oldest in SCHEMA_RELEASES else ""
    return [f"{len(old)} .workgang/ file(s) use an older format (schema {oldest}{made_by}): {names}. "
            f"Workgang still reads them; run `workgang upgrade --dry-run` to see the changes, then "
            f"`workgang upgrade` to apply them."]


# ==== planning an upgrade ======================================================================
@dataclass
class Change:
    rel: str
    kind: str
    from_schema: int
    to_schema: int
    old: str
    new: str

    def diff(self) -> str:
        return "".join(difflib.unified_diff(self.old.splitlines(keepends=True), self.new.splitlines(keepends=True),
                                            f"a/{self.rel}", f"b/{self.rel}"))


@dataclass
class Report:
    target: int
    changes: list[Change] = field(default_factory=list)
    db_from: int | None = None
    db_to: int | None = None
    steps: list[Migration] = field(default_factory=list)
    dry_run: bool = False
    backup: Path | None = None
    committed: bool = False

    @property
    def needed(self) -> bool:
        return bool(self.changes) or self.db_from != self.db_to

    def render(self, diffs: bool = True) -> str:
        if not self.needed:
            return f"Everything under .workgang/ is already at schema {self.target}; nothing to upgrade."
        out: list[str] = []
        verb = "would change" if self.dry_run else "changed"
        out.append(f"Upgrade to .workgang/ schema {self.target}: {len(self.changes)} file(s) {verb}.")
        for m in self.steps:
            out.append(f"  schema {m.from_schema} -> {m.to_schema}: {m.description}")
        for c in self.changes:
            out.append(f"  {c.rel}  (schema {c.from_schema} -> {c.to_schema})")
        if self.db_from != self.db_to:
            out.append(f"  .workgang/state.db  (user_version {self.db_from} -> {self.db_to})")
        if diffs:
            for c in self.changes:
                d = c.diff()
                if d:
                    out.append("")
                    out.append(d.rstrip("\n"))
        if self.dry_run:
            out.append("")
            out.append("Dry run: nothing was written. Run `workgang upgrade` to apply.")
        else:
            if self.backup:
                out.append("")
                out.append(f"Backup of .workgang/ (with state.db): {self.backup}")
            if self.committed:
                out.append("Committed the upgraded files on main.")
        return "\n".join(out)


def plan(repo: Path, migrations: list[Migration] | None = None) -> Report:
    """Work out every change an upgrade makes, without writing anything."""
    repo = Path(repo)
    migrations = MIGRATIONS if migrations is None else migrations
    target = check_registry(migrations)
    report = Report(target=target)
    lowest = target
    for path, kind in spec_files(repo):
        rel = path.relative_to(repo).as_posix()
        text = path.read_bytes().decode("utf-8")
        start = read_schema(kind, text, rel)
        if start > target:
            raise SchemaError(specs.too_new_message(rel, start))
        lowest = min(lowest, start)
        new = text
        for m in migrations[start:target]:
            new = set_schema(kind, m.files(kind, new), m.to_schema)
        if start < target:
            report.changes.append(Change(rel, kind, start, target, text, new))
    report.db_from = db_version(repo)
    if report.db_from is not None:
        if report.db_from > DB_VERSION:
            raise SchemaError(too_new_db_message(".workgang/state.db", report.db_from))
        report.db_to = DB_VERSION
    report.steps = list(migrations[lowest:target])
    return report


# ==== applying it ==============================================================================
def _git(repo: Path):
    from .config import Config
    from .gitops import Git
    try:
        main = Config.load(repo).get("git.main_branch", "main")
    except tomllib.TOMLDecodeError as e:
        raise UpgradeError(f".workgang/config.toml is not valid TOML: {e}") from None
    return Git(repo, main)


def _backup_root(repo: Path) -> Path:
    """Backups go in the git directory (never committed, never in the way), else under ~/.workgang."""
    from .gitops import Git, GitError
    try:
        common = Git(repo).out("rev-parse", "--git-common-dir")
    except (GitError, OSError):
        return Path.home() / ".workgang" / "backups" / repo.name
    base = Path(common) if Path(common).is_absolute() else (repo / common)
    return base.resolve() / "workgang-backups"


def backup(src: Path, root: Path) -> Path:
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest = root / f"upgrade-{stamp}" / ".workgang"
    shutil.copytree(src, dest)
    return dest.parent


def restore(fdir: Path, saved: Path) -> None:
    """Make ``fdir`` byte-identical to the backup copy ``saved``."""
    for f in sorted(fdir.rglob("*"), reverse=True):
        rel = f.relative_to(fdir)
        if f.is_file() and not (saved / rel).exists():
            f.unlink()
    for f in saved.rglob("*"):
        dest = fdir / f.relative_to(saved)
        if f.is_dir():
            dest.mkdir(parents=True, exist_ok=True)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)


def validate(repo: Path, target: int) -> None:
    """Check that the upgraded project loads and records ``target`` everywhere."""
    from .config import Config
    for path, kind in spec_files(repo):
        rel = path.relative_to(repo).as_posix()
        got = read_schema(kind, path.read_text(encoding="utf-8"), rel)
        if got != target:
            raise UpgradeError(f"{rel} is at schema {got} after the upgrade, expected {target}")
    specs.load_all(repo)
    Config.load(repo)
    dbv = db_version(repo)
    if dbv is not None and dbv != DB_VERSION:
        raise UpgradeError(f".workgang/state.db is at user_version {dbv} after the upgrade, expected {DB_VERSION}")


def _upgrade_db(repo: Path, steps: list[Migration]) -> None:
    """Run the file migrations' ``db`` steps and bring the layout to ``DB_VERSION``, in one transaction."""
    con = sqlite3.connect(_db_path(repo), isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            for m in steps:
                if m.db is not None:
                    m.db(con)
            if not con.in_transaction:   # a step committed: carry on in a new transaction
                con.execute("BEGIN IMMEDIATE")
            migrate_db(con)
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()


def upgrade(repo: Path, dry_run: bool = False, migrations: list[Migration] | None = None,
            commit: bool = True) -> Report:
    """Upgrade every ``.workgang/`` file (and ``state.db``) to the newest schema.

    Stop ``workgang serve`` first. On any failure after the backup is taken, ``.workgang/`` is restored
    from it and :class:`UpgradeError` is raised.
    """
    repo = Path(repo).resolve()
    migrations = MIGRATIONS if migrations is None else migrations
    try:
        report = plan(repo, migrations)
    except UpgradeError:
        raise
    except SchemaError as e:
        raise UpgradeError(str(e)) from None
    except Exception as e:
        raise UpgradeError(f"a migration failed while working out the changes; nothing was written: {e}") from e
    report.dry_run = dry_run
    if dry_run or not report.needed:
        return report

    git = None
    rels = [c.rel for c in report.changes]
    if commit and rels:
        git = _git(repo)
        branch = git.current_branch()
        if branch != git.main:
            raise UpgradeError(f"the repository is on '{branch}', not {git.main}; check out {git.main} and retry")
        dirty = git.out("status", "--porcelain", "--", *rels)
        if dirty:
            raise UpgradeError("these files have uncommitted changes; commit or discard them first:\n" + dirty)

    fdir = specs.workgang_dir(repo)
    root = _backup_root(repo)
    saved = backup(fdir, root)
    report.backup = saved
    try:
        for c in report.changes:
            (repo / c.rel).write_text(c.new, encoding="utf-8", newline="")
        if report.db_from is not None and (report.db_from != report.db_to or any(m.db for m in report.steps)):
            _upgrade_db(repo, report.steps)
        validate(repo, report.target)
        if git is not None:
            report.committed = git.commit_paths_on_main(
                [repo / r for r in rels],
                f"workgang: upgrade .workgang/ files to schema {report.target}\n\n"
                + "\n".join(f"- {m.description}" for m in report.steps))
    except BaseException as e:
        if git is not None:
            git.run("reset", "-q", "--", *rels, check=False)
        restore(fdir, saved / ".workgang")
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        raise UpgradeError(f"upgrade failed and .workgang/ was restored from {saved}: {e}") from e
    return report
