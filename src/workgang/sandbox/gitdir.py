"""A sandboxed session's own git directory (security finding H2, T118).

The repository's shared git directory (``git rev-parse --git-common-dir``) is mounted read-only into the container.
A session in a task worktree still needs to commit, so before it starts Workgang builds it a git directory of its
own, ``<common>/workgang-sandbox/<task>`` (the *shadow*), and mounts it read-write over the worktree's entry in the
common dir (``<common>/worktrees/<name>``, which the worktree's ``.git`` file names):

* ``worktrees/<name>/``: copies of the worktree's ``HEAD``, ``index`` and ``info``, with ``commondir`` naming the
  shadow;
* ``objects/``: empty, with ``info/alternates`` naming the repository's objects (read-only in the container), so
  every existing commit is readable and new objects are written here;
* ``packed-refs``: a copy of the repository's refs when the session starts, so ``main`` and the rest read as usual;
* copies of ``config``, ``info``, ``hooks`` and ``shallow``.

Everything the session does with git (commit, rebase, reset, ``update-ref refs/heads/main``, ``gc``) stays in the
shadow. When it ends, Workgang (:func:`finish`) reads the commit the shadow's ``HEAD`` names, without running git on
the shadow, copies the objects it needs into the repository through ``pack-objects | index-pack`` (every object is
hashed again on the way in), checks that the commit is complete, and moves the task's branch to it with a
compare-and-swap. Nothing else from the shadow is used, and it is deleted afterwards.

Independently, while the session runs, Workgang keeps a record of ``main``, the ``workgang/`` branches and the
``workgang/pre-*`` tags (``Git.watch_refs``), updated by every ref move Workgang makes itself. A protected ref that
moved without Workgang (possible only if a mount is too broad) is reported when the session ends and recorded, and
landing and rollback refuse while it is not back (``Git.refs_moved``).
"""
from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..gitops import BRANCH_PREFIX, SANDBOX_DIR, Git, GitError, _rm_readonly
from . import Mount

_HEX = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_BRANCH = re.compile(r"refs/heads/[A-Za-z0-9._/-]{1,200}")
_HEAD_MAX = 4096
COPY_DIRS = ("info", "hooks")
ADMIN_COPY = ("index", "config.worktree")


class RefsMoved(GitError):
    """Protected refs moved without Workgang while a sandboxed session ran."""

    def __init__(self, text: str, moved: list[dict[str, str]]):
        self.moved = moved
        super().__init__(text)


@dataclass
class Shadow:
    task_id: str
    worktree: Path
    common: Path
    gitdir: Path        # the worktree's real entry in the common dir (<common>/worktrees/<name>)
    root: Path          # the session's own git directory
    branch: str         # refs/heads/workgang/<task>
    start: str          # the branch's commit when the session started
    repo: Path = field(default_factory=Path)
    main: str = "main"
    worktree_root: Path = field(default_factory=Path)

    @property
    def admin(self) -> Path:
        return self.root / "worktrees" / self.gitdir.name

    @property
    def meta(self) -> Path:
        return self.root.parent / f"{self.root.name}.json"

    def mounts(self) -> list[Mount]:
        """Read-write: the shadow itself, and its worktree entry over the real one."""
        return [Mount(str(self.root), str(self.root)), Mount(str(self.admin), str(self.gitdir))]

    def git(self) -> Git:
        return Git(self.repo, self.main, self.worktree_root)

    def to_dict(self) -> dict[str, str]:
        return {k: str(getattr(self, k)) for k in ("task_id", "worktree", "common", "gitdir", "root", "branch",
                                                   "start", "repo", "main", "worktree_root")}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Shadow":
        paths = ("worktree", "common", "gitdir", "root", "repo", "worktree_root")
        return cls(**{k: (Path(d[k]) if k in paths else str(d[k])) for k in cls.__dataclass_fields__})


@dataclass
class Finished:
    tip: str = ""                   # the commit the task's branch now points at
    imported: bool = False          # the session made commits and they were taken
    moved: list[dict[str, str]] = field(default_factory=list)
    problem: str = ""               # the session's commits could not be taken (its files are still in the worktree)

    def failure(self, git: Git | None = None) -> str:
        """The session failure to report, or ""."""
        if self.moved:
            return git.refs_moved_text(self.moved) if git is not None else "protected refs moved"
        return self.problem


def safe_name(task_id: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "-" for c in task_id).strip(".") or "session"


def usable(record: dict[str, Any] | None) -> bool:
    """Whether an engine record of a worktree (``Git.worktree_record``) allows a shadow: a linked task worktree."""
    return bool(record and not record.get("refused") and record.get("repo") and record.get("worktree_root")
                and record.get("name") and record.get("common_dir") and record.get("gitdir"))


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, onerror=_rm_readonly)
    elif path.exists() or path.is_symlink():
        path.unlink()


def prepare(record: dict[str, Any], task_id: str) -> Shadow:
    """Build the session's own git directory from Workgang's record of the worktree, and start the ref record. A
    shadow left by a session that Workgang never finished (it stopped meanwhile) is finished first; RefsMoved if
    protected refs moved meanwhile, GitError if its commits can't be taken."""
    common, gitdir = Path(record["common_dir"]), Path(record["gitdir"])
    root = common / SANDBOX_DIR / safe_name(task_id)
    name = str(record["name"])
    shadow = Shadow(task_id=task_id, worktree=Path(record["worktree"]), common=common, gitdir=gitdir, root=root,
                    branch=f"refs/heads/{BRANCH_PREFIX}{name}", start="", repo=Path(record["repo"]),
                    main=str(record.get("main") or "main"), worktree_root=Path(record["worktree_root"]))
    git = shadow.git()
    if shadow.meta.exists():
        left = recover(shadow.meta)
        if left is not None and left.failure():
            raise RefsMoved(left.failure(git), left.moved) if left.moved else GitError(left.problem)
    if root.exists() or root.is_symlink():
        _remove(root)
    shadow.start = git.run("rev-parse", "--verify", "--quiet", f"{shadow.branch}^{{commit}}",
                           check=False).stdout.strip()
    try:
        _build(git, shadow)
        _write(shadow.meta, json.dumps({"shadow": shadow.to_dict()}, indent=1, sort_keys=True))
        git.watch_refs(task_id, shadow.branch, shadow.meta)
    except BaseException:
        _remove(root)
        _remove(shadow.meta)
        raise
    return shadow


def _build(git: Git, s: Shadow) -> None:
    root, common = s.root, s.common
    (root / "objects" / "pack").mkdir(parents=True)
    (root / "refs" / "heads").mkdir(parents=True)
    (root / "refs" / "tags").mkdir(parents=True)
    _write(root / "objects" / "info" / "alternates", f"{(common / 'objects').as_posix()}\n")
    _write(root / "HEAD", f"ref: refs/heads/{s.main}\n")
    shutil.copyfile(common / "config", root / "config")
    for key in ("extensions.refstorage", "core.worktree"):     # the shadow keeps its refs in files, here
        git.run("config", "--file", str(root / "config"), "--unset-all", key, check=False)
    lines = []
    for line in git.run("for-each-ref", "--format=%(objectname) %(refname)").stdout.splitlines():
        sha, _, ref = line.partition(" ")
        if _HEX.fullmatch(sha) and ref.startswith("refs/") and " " not in ref:
            lines.append(f"{sha} {ref}\n")
    _write(root / "packed-refs", "".join(sorted(lines, key=lambda ln: ln.split(" ", 1)[1].encode())))
    for d in COPY_DIRS:
        if (common / d).is_dir():
            shutil.copytree(common / d, root / d, symlinks=True)
    if (common / "shallow").is_file():
        shutil.copyfile(common / "shallow", root / "shallow")
    admin = s.admin
    admin.mkdir(parents=True)
    head = (s.gitdir / "HEAD").read_text(encoding="utf-8", errors="replace")
    _write(admin / "HEAD", head if head.endswith("\n") else head + "\n")
    _write(admin / "gitdir", (s.gitdir / "gitdir").read_text(encoding="utf-8", errors="replace"))
    _write(admin / "commondir", f"{root.as_posix()}\n")
    for f in ADMIN_COPY:
        if (s.gitdir / f).is_file():
            shutil.copyfile(s.gitdir / f, admin / f)
    if (s.gitdir / "info").is_dir():
        shutil.copytree(s.gitdir / "info", admin / "info", symlinks=True)


def _read_small(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        return ""
    with path.open("rb") as f:
        return f.read(_HEAD_MAX).decode("utf-8", "replace").strip()


def session_head(s: Shadow) -> tuple[str, str]:
    """The commit the shadow's ``HEAD`` names, read from its files (git never runs on the shadow, whose config and
    refs are the session's to write), or ("", why not)."""
    head = _read_small(s.admin / "HEAD")
    if _HEX.fullmatch(head):
        return head, ""
    if not head.startswith("ref: "):
        return "", "the session's HEAD can't be read"
    ref = head[5:].strip()
    if not _BRANCH.fullmatch(ref) or ".." in ref or "//" in ref or ref.endswith((".lock", "/")):
        return "", f"the session's HEAD names {ref[:200]!r}, which is not a branch"
    loose = s.root / ref
    try:
        inside = (s.root / "refs").resolve() in loose.resolve().parents
    except OSError:
        inside = False
    if inside:
        value = _read_small(loose)
        if _HEX.fullmatch(value):
            return value, ""
    for line in _read_small_lines(s.root / "packed-refs"):
        sha, _, name = line.partition(" ")
        if name == ref and _HEX.fullmatch(sha):
            return sha, ""
    return "", f"the session's branch {ref} has no commit"


def _read_small_lines(path: Path, limit: int = 64 << 20) -> list[str]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        return []
    return path.read_text(encoding="utf-8", errors="replace").splitlines()


def _clean_objects(s: Shadow) -> None:
    """Before Workgang reads the session's objects: no symlinks (they could point at any folder on this computer),
    and nothing but loose objects, packs and their indexes; ``alternates`` names the repository's objects again."""
    objects = s.root / "objects"
    if objects.is_symlink() or not objects.is_dir():
        raise GitError("the session's object directory was replaced")
    for dirpath, dirnames, filenames in os.walk(objects):
        for n in dirnames + filenames:
            if os.path.islink(os.path.join(dirpath, n)):
                raise GitError(f"the session's object directory holds a symbolic link ({n})")
    _remove(objects / "info")
    _write(objects / "info" / "alternates", f"{(s.common / 'objects').as_posix()}\n")
    pack = objects / "pack"
    if pack.is_dir():
        for f in pack.iterdir():
            if not f.name.endswith((".pack", ".idx")):
                _remove(f)


def finish(s: Shadow) -> Finished:
    """After the container is gone: take the session's commits (see the module docstring), end the ref record, and
    delete the shadow. Never raises for what the session did; ``Finished.failure()`` says what went wrong."""
    git = s.git()
    out = Finished(tip=s.start)
    try:
        tip, why = session_head(s)
        if not tip:
            out.problem = f"Workgang could not take the session's commits: {why}. Its files are still in the worktree."
        elif tip != s.start:
            _clean_objects(s)
            git.import_objects(tip, [s.start] if s.start else [], s.root / "objects")
            p = git.run("update-ref", "-m", f"workgang: commits from the sandboxed session of {s.task_id}", s.branch,
                        tip, s.start or "0" * len(tip), check=False)
            if p.returncode != 0:
                raise GitError(f"the task's branch moved meanwhile: {(p.stderr or p.stdout).strip()}")
            git.run("reset", "-q", cwd=s.worktree)        # the index follows the new commit; files stay as they are
            out.tip, out.imported = tip, True
    except (GitError, OSError) as e:
        out.problem = f"Workgang could not take the session's commits: {e}. Its files are still in the worktree."
    finally:
        try:
            out.moved = git.unwatch_refs(s.task_id)
        finally:
            for p_ in (s.root, s.meta):
                try:
                    _remove(p_)
                except OSError:
                    pass
    return out


def recover(meta: Path) -> Finished | None:
    """Finish the shadow a session left when Workgang stopped while it ran (``prepare`` calls this). The ref record
    is resumed from the file it was kept in, with the moves Workgang made before it stopped."""
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
        s = Shadow.from_dict(data["shadow"])
        expected = {str(k): str(v) for k, v in (data.get("expected") or {}).items()}
    except (OSError, ValueError, KeyError, TypeError):
        _remove(meta)
        return None
    s.git().watch_refs(s.task_id, s.branch, meta, expected=expected)
    return finish(s)
