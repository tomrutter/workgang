"""Git operations: worktrees per task, commits, the merge gate and rollback.

Everything shells out to ``git`` (more predictable on Windows than a binding library). All calls
are synchronous; the engine runs them in a worker thread under a single merge lock.

Convention: the managed repo's primary checkout stays on the main branch. Workgang commits spec and
decision files there and lands each merged task with a compare-and-swap on ``refs/heads/main`` (see
``land``), then brings the checkout forward with ``read-tree -m -u``. Sessions only ever work in their
own worktree on branch ``workgang/<task-id>``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import procs

BRANCH_PREFIX = "workgang/"
TAG_PREFIX = "workgang/pre-"
TRAILER = "Workgang-Task"
INTEGRATION_DIR = "_integration"        # <worktree_root>/_integration: the reusable integration worktree (T19)
INTEGRATION_BRANCH_PREFIX = "workgang/int/"
# T91: a git that was killed leaves its lock file behind, and every later git call in that worktree then fails.
STALE_LOCK_S = 2.0                                  # a live git holds a lock for moments, not seconds
_LOCK_HELD = re.compile(r"Unable to create '([^']+\.lock)': File exists")
KILLED_EXIT = (137, 143)                            # 128 + SIGKILL / SIGTERM, as a shell reports a killed git
# H2 (T118): <common>/workgang-sandbox holds each sandboxed session's own git directory and Workgang's record of refs
# that moved outside Workgang while one ran (REFS_MOVED). Containers see the common dir read-only.
SANDBOX_DIR = "workgang-sandbox"
REFS_MOVED = "refs-moved.json"
# git commands that never move a ref: the ref watch skips its before/after snapshot around them
_KEEPS_REFS = frozenset({"rev-parse", "for-each-ref", "log", "show", "diff", "diff-tree", "merge-base", "status",
                         "ls-files", "ls-remote", "cat-file", "rev-list", "show-ref", "patch-id", "describe",
                         "name-rev", "check-ignore", "var", "version", "count-objects", "config", "hash-object",
                         "pack-objects", "index-pack"})
# T128: the core.hooksPath Workgang's own git calls get when the configured one can't be trusted. git treats a leading
# "/" as absolute on Windows too, and finds no hooks under it there or anywhere else.
NO_HOOKS = "/dev/null"


class GitError(RuntimeError):
    pass


class WorktreeTampered(GitError):
    """A task worktree's ``.git`` file no longer names the git directory Workgang created (security finding C1):
    Workgang refuses to run git there. A session can write that file, and a redirected one would make Workgang's own
    git calls run the session's hooks and config on the host, and the sandbox mount a folder of the session's
    choosing."""

    def __init__(self, task_id: str, worktree: Path, detail: str):
        self.task_id, self.worktree, self.detail = task_id, Path(worktree), detail
        super().__init__(f"refused to run git in {worktree}: its .git file was changed ({detail})")


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _path_file(path: Path, base: Path) -> Path:
    """The path held by a one-line git link file (``gitdir``, ``commondir``), resolved against ``base``."""
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    if not text or "\n" in text:
        raise ValueError(f"{path.name} in {base} does not hold one path")
    p = Path(text)
    return (p if p.is_absolute() else base / p).resolve()


def check_linked_worktree(worktree: Path, common: Path | None = None,
                          gitdir: Path | None = None) -> tuple[Path, Path]:
    """Check that ``worktree`` is a linked worktree whose ``.git`` file names ``gitdir`` (``<common>/worktrees/<n>``)
    and that the gitdir's ``commondir`` and ``gitdir`` files still link back to ``common`` and to this worktree.
    Returns ``(gitdir, common)``; raises ValueError saying what is wrong.

    ``common`` and ``gitdir`` are Workgang's own record. Without them (a backend run outside the engine) the check is
    structural: the git directories must exist outside the worktree, so a ``.git`` file the session wrote can't point
    at a folder inside it."""
    wt = Path(worktree).resolve()
    dotgit = wt / ".git"
    if dotgit.is_symlink() or not dotgit.is_file():
        raise ValueError(f"{dotgit} is not the plain file git created")
    raw = dotgit.read_text(encoding="utf-8", errors="replace")
    m = re.fullmatch(r"gitdir: ([^\r\n]+)\r?\n?", raw)
    if not m:
        raise ValueError(f"{dotgit} does not hold a single gitdir line")
    named = Path(m.group(1).strip())
    named = (named if named.is_absolute() else wt / named).resolve()
    if gitdir is not None and not _same_path(named, Path(gitdir).resolve()):
        raise ValueError(f".git names {named}, but Workgang created {Path(gitdir).resolve()}")
    if named.parent.name != "worktrees":
        raise ValueError(f".git names {named}, which is not in a repository's worktrees folder")
    cdir = named.parent.parent
    if common is not None and not _same_path(cdir, Path(common).resolve()):
        raise ValueError(f".git names a git directory of {cdir}, not of {Path(common).resolve()}")
    if common is None and (_same_path(cdir, wt) or wt in cdir.parents):
        raise ValueError(f".git names {named}, inside the worktree itself")
    try:
        back_common = _path_file(named / "commondir", named)
        back_wt = _path_file(named / "gitdir", named)
    except OSError as e:
        raise ValueError(f"{named} is missing its links back to the repository ({e.__class__.__name__})") from None
    if not _same_path(back_common, cdir):
        raise ValueError(f"{named / 'commondir'} names {back_common}, not {cdir}")
    if not _same_path(back_wt, dotgit):
        raise ValueError(f"{named / 'gitdir'} names {back_wt}, not {dotgit}")
    if (cdir / "commondir").exists():
        raise ValueError(f"{cdir} has a commondir file: it redirects the repository itself")
    return named, cdir


@dataclass
class GateResult:
    ok: bool
    stage: str      # "rebase" | "gate" | "merge" | "main_moved" | "checkout" | "push" | "push_lease" | "ok"
    output: str


@dataclass
class LandResult(GateResult):
    """Outcome of ``Git.land``. ``stage`` is "ok", "main_moved" (nothing landed; re-validate), "checkout"
    (the primary checkout has edits the landing would overwrite; nothing landed) or "merge"."""
    landed_sha: str = ""
    checkout_synced: bool = False


class _RefWatch:
    """The refs a sandboxed session must not move, as Workgang last knew them (security finding H2, T118): one
    record per open session (``open[task_id]``: its own branch, the expected value of every other protected ref and
    the file the record is kept in, for a restart). Shared by every ``Git`` of the same repository in this process,
    so the engine's own ref moves update the record whichever ``Git`` made them."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.open: dict[str, dict[str, Any]] = {}

    def saw(self, before: dict[str, str], after: dict[str, str]) -> None:
        """Workgang itself moved refs (one git command, ``before`` and ``after`` it): fold that into every record."""
        changed = {r for r in set(before) | set(after) if before.get(r) != after.get(r)}
        if not changed:
            return
        with self.lock:
            for rec in self.open.values():
                for ref in changed - {rec["own"]}:
                    if ref in after:
                        rec["expected"][ref] = after[ref]
                    else:
                        rec["expected"].pop(ref, None)
                _save_watch(rec)


_watches: dict[str, _RefWatch] = {}
_watches_lock = threading.Lock()


def _save_watch(rec: dict[str, Any]) -> None:
    meta = rec.get("meta")
    if not meta:
        return
    try:
        data = json.loads(Path(meta).read_text(encoding="utf-8")) if Path(meta).exists() else {}
        data["expected"] = rec["expected"]
        Path(meta).write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8", newline="\n")
    except (OSError, ValueError):
        pass


def _rm_readonly(func, path, _exc):  # Windows: git objects are read-only
    os.chmod(path, stat.S_IWRITE)
    func(path)


class Git:
    def __init__(self, repo: Path, main_branch: str = "main", worktree_root: Path | None = None):
        self.repo = Path(repo).resolve()
        self.main = main_branch
        self.worktree_root = Path(worktree_root) if worktree_root else (
            Path.home() / ".workgang" / "worktrees" / self.repo.name)
        # C1: the gitdir Workgang created for each worktree under worktree_root (by folder name), and who to tell
        # when a worktree's .git file no longer names it: on_tampered(name, worktree, detail), before the refusal.
        self._gitdirs: dict[str, Path] = {}
        self.on_tampered: Callable[[str, Path, str], None] | None = None

    # ---- plumbing -----------------------------------------------------------------------------
    def run(self, *args: str, cwd: Path | None = None, check: bool = True,
            timeout: float | None = 300, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        # in a task worktree: checked against Workgang's record, then run on that gitdir and folder explicitly, so
        # whatever the worktree's .git file says afterwards can't redirect the call (C1)
        pinned = self.worktree_git(cwd) if cwd is not None else None
        full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true", **(env or {}), **(pinned or {})}
        # T128: a relative core.hooksPath (husky's ".husky/_") resolves in whichever checkout git runs in, so in a task
        # worktree it names hooks the session wrote. Every call gets an absolute hooks path instead (``hooks_path``).
        argv = ["git", *args] if args[:1] == ("config",) else ["git", "-c", f"core.hooksPath={self.hooks_path()}", *args]
        # H2: while a sandboxed session runs, every ref Workgang itself moves is noted, so that a ref that moved
        # without Workgang is told apart when the session ends
        watch = self._ref_watch() if args and args[0] not in _KEEPS_REFS else None
        before = self.protected_refs() if watch is not None else None
        try:
            p = subprocess.run(argv, cwd=str(cwd or self.repo), capture_output=True, text=True,
                               encoding="utf-8", errors="replace", env=full_env, timeout=timeout)
            if p.returncode != 0 and self._clear_stale_lock(p.stderr):   # once: a killed git's lock in a worktree
                p = subprocess.run(argv, cwd=str(cwd or self.repo), capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", env=full_env, timeout=timeout)
        finally:
            if watch is not None and before is not None:
                watch.saw(before, self.protected_refs())
        if check and p.returncode != 0:
            raise GitError(f"git {' '.join(args)} failed ({p.returncode}): {p.stderr.strip() or p.stdout.strip()}")
        return p

    def common_dir(self) -> Path | None:
        """The primary checkout's git common dir (absolute), asked once. Never taken from a task worktree."""
        if not hasattr(self, "_common"):
            p = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=str(self.repo), capture_output=True,
                               text=True, encoding="utf-8", errors="replace")
            common = Path(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None
            if common is not None and not common.is_absolute():
                common = self.repo / common
            self._common = common.resolve() if common is not None else None
        return self._common

    def _config_files(self) -> list[Path]:
        """The config files a change to core.hooksPath is likely to be made in (system config is not watched)."""
        files = [Path.home() / ".gitconfig",
                 Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "git" / "config"]
        if os.environ.get("GIT_CONFIG_GLOBAL"):
            files.append(Path(os.environ["GIT_CONFIG_GLOBAL"]))
        common = self.common_dir()
        if common is not None:
            files.append(common / "config")
        return files

    def hooks_path(self) -> str:
        """The absolute ``core.hooksPath`` every git call Workgang makes runs with (T128).

        The configured value is read in the primary checkout. A relative one (husky's ``.husky/_``) is resolved against
        the primary checkout, as git would there, so the hooks your own commits on main run are the ones Workgang's
        commits, rebases and merges in task worktrees run too, never a copy a session wrote in its worktree. With no
        value, it is git's default, ``<common dir>/hooks``. A path inside the worktree root (where every task worktree
        lives), or a value that can't be read, gives ``NO_HOOKS``: no hooks at all. Cached until a config file changes.
        """
        key = []
        for f in self._config_files():
            try:
                st = f.stat()          # git rewrites a config file by renaming a new one over it: a new inode
                key.append((str(f), st.st_mtime_ns, st.st_size, st.st_ino))
            except OSError:
                key.append((str(f), None))
        cached = getattr(self, "_hooks", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        self._hooks = (key, self._resolve_hooks_path())
        return self._hooks[1]

    def _resolve_hooks_path(self) -> str:
        p = subprocess.run(["git", "config", "--path", "--get", "core.hooksPath"], cwd=str(self.repo),
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if p.returncode == 1 and not p.stdout.strip():          # not set: git's default
            common = self.common_dir()
            if common is None:
                return NO_HOOKS
            path = common / "hooks"
        elif p.returncode != 0:
            return NO_HOOKS
        else:
            value = p.stdout.rstrip("\r\n")
            path = Path(value)
            if not path.is_absolute():
                path = self.repo / value
        try:
            path = path.resolve()
            root = self.worktree_root.resolve()
        except (OSError, RuntimeError):
            return NO_HOOKS
        if path == root or root in path.parents:
            return NO_HOOKS                                     # a session could write hooks there
        return path.as_posix()

    def _worktrees_admin(self) -> Path | None:
        """``<git common dir>/worktrees``: where git keeps each linked worktree's index and locks."""
        common = self.common_dir()
        return common / "worktrees" if common is not None else None

    # ---- the worktree guard (security finding C1) -----------------------------------------------
    def worktree_name(self, cwd: Path) -> str | None:
        """The folder under ``worktree_root`` that ``cwd`` is in (a task id, or the integration worktree), or None
        when ``cwd`` is not in a worktree Workgang manages."""
        try:
            root = self.worktree_root.resolve()
            rel = Path(cwd).resolve().relative_to(root)
        except (ValueError, OSError):
            return None
        return rel.parts[0] if rel.parts else None

    def expected_gitdir(self, name: str) -> Path | None:
        """The gitdir Workgang created for worktree ``name``: recorded when it was added, else (after a restart) the
        folder in the primary checkout's ``<common>/worktrees`` that git registered for it, whose ``gitdir`` file
        links back to it. Both come from the repository's side, never from the worktree's own ``.git`` file."""
        if name in self._gitdirs:
            return self._gitdirs[name]
        admin = self._worktrees_admin()
        if admin is None or not admin.is_dir():
            return None
        want = (self.worktree_root / name).resolve() / ".git"
        candidates = [admin / name, *sorted(d for d in admin.iterdir() if d.name != name)]
        for d in candidates:
            try:
                if (d / "gitdir").is_file() and _same_path(_path_file(d / "gitdir", d), want):
                    self._gitdirs[name] = d.resolve()
                    return self._gitdirs[name]
            except (OSError, ValueError):
                continue
        return None

    def _record_gitdir(self, name: str) -> None:
        """Record the gitdir of a worktree just added (``create_worktree``, ``integration_checkout``)."""
        self._gitdirs.pop(name, None)
        self.expected_gitdir(name)

    def worktree_record(self, cwd: Path) -> dict[str, str] | None:
        """Workgang's record of the worktree ``cwd`` is in, after the guard: ``worktree``, ``gitdir`` and
        ``common_dir``. None outside the worktrees Workgang manages; WorktreeTampered when the check fails."""
        env = self.worktree_git(cwd)
        if env is None:
            return None
        common = self.common_dir()
        return {"worktree": env["GIT_WORK_TREE"], "gitdir": env["GIT_DIR"], "common_dir": str(common),
                # H2: what a sandboxed run needs to give the container a git directory of its own
                "repo": str(self.repo), "main": self.main, "worktree_root": str(self.worktree_root),
                "name": self.worktree_name(cwd) or ""}

    # ---- refs a sandboxed session must not move (security finding H2, T118) ----------------------
    def protected_refs(self) -> dict[str, str]:
        """``{ref: sha}`` for main, every ``workgang/`` branch and every ``workgang/pre-*`` rollback tag."""
        p = self.run("for-each-ref", "--format=%(objectname) %(refname)", f"refs/heads/{self.main}",
                     f"refs/heads/{BRANCH_PREFIX.rstrip('/')}", f"refs/tags/{TAG_PREFIX}*", check=False)
        out: dict[str, str] = {}
        for line in p.stdout.splitlines():
            sha, _, ref = line.partition(" ")
            if ref:
                out[ref] = sha
        return out

    def _watch_key(self) -> str:
        common = self.common_dir()
        return os.path.normcase(str(common)) if common is not None else ""

    def _ref_watch(self) -> _RefWatch | None:
        with _watches_lock:
            w = _watches.get(self._watch_key())
        return w if w is not None and w.open else None

    def watch_refs(self, task_id: str, own_ref: str, meta: Path | None = None,
                   expected: dict[str, str] | None = None) -> dict[str, str]:
        """Start the record for a sandboxed session of ``task_id``: every protected ref but ``own_ref`` (the task's
        branch, which the session moves through Workgang), as it is now, or ``expected`` (a record kept in ``meta``
        before a restart). Workgang's own ref moves update it until :meth:`unwatch_refs`."""
        snap = dict(expected) if expected is not None else self.protected_refs()
        snap.pop(own_ref, None)
        rec = {"own": own_ref, "expected": snap, "meta": str(meta) if meta else ""}
        with _watches_lock:
            w = _watches.setdefault(self._watch_key(), _RefWatch())
        with w.lock:
            w.open[task_id] = rec
            _save_watch(rec)
        return dict(snap)

    def unwatch_refs(self, task_id: str) -> list[dict[str, str]]:
        """End the record of ``task_id``'s session and return the protected refs that moved without Workgang while
        it ran (``ref``, ``expected``, ``found``; "" for a ref that is missing). Branches of other tasks that are
        checked out in a worktree of their own are left out unless that task runs sandboxed too: their own
        (unsandboxed) session moves them. What moved is also recorded in ``REFS_MOVED``, which landing checks."""
        with _watches_lock:
            w = _watches.get(self._watch_key())
        if w is None:
            return []
        with w.lock:
            rec = w.open.pop(task_id, None)
            boxed = set(w.open)
        if rec is None:
            return []
        now = self.protected_refs()
        now.pop(rec["own"], None)
        expected: dict[str, str] = rec["expected"]
        in_use = self._branches_in_worktrees()
        prefix = f"refs/heads/{BRANCH_PREFIX}"
        moved = []
        for ref in sorted(set(expected) | set(now)):
            if expected.get(ref, "") == now.get(ref, ""):
                continue
            if ref.startswith(prefix) and ref in in_use and ref[len(prefix):] not in boxed:
                continue
            moved.append({"ref": ref, "expected": expected.get(ref, ""), "found": now.get(ref, ""),
                          "task_id": task_id})
        if moved:
            self._record_moved(moved)
        return moved

    def _branches_in_worktrees(self) -> set[str]:
        out = self.run("worktree", "list", "--porcelain", check=False).stdout
        return {ln[len("branch "):].strip() for ln in out.splitlines() if ln.startswith("branch ")}

    def _moved_file(self) -> Path | None:
        common = self.common_dir()
        return common / SANDBOX_DIR / REFS_MOVED if common is not None else None

    def _record_moved(self, moved: list[dict[str, str]]) -> None:
        path = self._moved_file()
        if path is None:
            return
        try:
            have = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        except (OSError, ValueError):
            have = []
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([*(have if isinstance(have, list) else []),
                                    *({**m, "at": stamp} for m in moved)], indent=1),
                        encoding="utf-8", newline="\n")

    def refs_moved(self, candidate: str = "") -> list[dict[str, str]]:
        """Protected refs that moved without Workgang while a sandboxed session ran (``unwatch_refs``) and are still
        not back: landing and rollback refuse while there are any. An entry stops counting once its ref again
        holds what Workgang expected and no longer carries what was found, unless ``candidate`` (the commit about to
        land) carries it: a branch rebased onto a planted main would bring it back. Deleting ``REFS_MOVED`` clears
        them all. A file that can't be read counts as one entry, so a broken record never lets a landing through."""
        path = self._moved_file()
        if path is None or not path.exists():
            return []
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(entries, list):
                raise ValueError("not a list")
        except (OSError, ValueError) as e:
            return [{"ref": "?", "expected": "", "found": "", "task_id": "", "error": f"{path} can't be read: {e}"}]
        live = []
        for m in entries:
            if not isinstance(m, dict) or not isinstance(m.get("ref"), str):
                continue
            cur = self.run("rev-parse", "--verify", "--quiet", f"{m['ref']}^{{commit}}", check=False).stdout.strip()
            exp, found = str(m.get("expected") or ""), str(m.get("found") or "")
            if not self._back(exp, found, cur) or (
                    candidate and found and self.is_ancestor(found, candidate)
                    and not (exp and self.is_ancestor(found, exp))):
                live.append(m)
        return live

    def _back(self, expected: str, found: str, cur: str) -> bool:
        if not expected:                   # a ref that appeared: back once it is gone or no longer holds it
            return not cur or not self.is_ancestor(found, cur)
        if not cur or not self.is_ancestor(expected, cur):
            return False
        return not found or not self.is_ancestor(found, cur) or self.is_ancestor(found, expected)

    def refs_moved_text(self, moved: list[dict[str, str]]) -> str:
        """What to tell a person about ``refs_moved``."""
        lines = []
        for m in moved:
            if m.get("error"):
                lines.append(f"- {m['error']}")
                continue
            lines.append(f"- {m['ref']}: Workgang expected {m['expected'][:12] or '(no ref)'}, found "
                         f"{m['found'][:12] or '(deleted)'}" + (f" (while {m['task_id']} ran sandboxed)"
                                                                if m.get("task_id") else ""))
        return ("These refs moved without Workgang while a sandboxed session ran, so Workgang won't land or roll "
                "back until they are checked (security finding H2):\n" + "\n".join(lines) +
                f"\n\nIf you moved them yourself, delete {self._moved_file()}. Otherwise put each ref back to what "
                "Workgang expected (for example `git update-ref <ref> <expected sha>`), look at the commits that "
                "were found, then retry.")

    def import_objects(self, tip: str, have: list[str], store: Path) -> None:
        """Copy the objects reachable from ``tip`` (and not from ``have``) out of a session's own object directory
        ``store`` into the repository. ``index-pack`` hashes every object again, so an object only ever lands under
        its real name; afterwards ``tip`` must be complete without ``store``. GitError otherwise."""
        def complete() -> bool:
            p = self.run("rev-list", "--objects", "--quiet", tip, *(["--not", *have] if have else []), check=False)
            return p.returncode == 0
        if self.run("cat-file", "-e", f"{tip}^{{commit}}", check=False).returncode == 0 and complete():
            return
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(store)}
        safe = ["-c", "core.commitGraph=false", "-c", "core.multiPackIndex=false", "-c", "pack.useBitmaps=false",
                "-c", "pack.readReverseIndex=false"]
        revs = "\n".join([tip, *(["--not", *have] if have else [])]) + "\n"
        pack = subprocess.Popen(["git", *safe, "pack-objects", "--revs", "--stdout", "-q"], cwd=str(self.repo),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        try:
            assert pack.stdin is not None and pack.stdout is not None
            pack.stdin.write(revs.encode())
            pack.stdin.close()
            idx = subprocess.run(["git", "index-pack", "--stdin"], cwd=str(self.repo), stdin=pack.stdout,
                                 capture_output=True, env={k: v for k, v in env.items()
                                                           if k != "GIT_ALTERNATE_OBJECT_DIRECTORIES"},
                                 timeout=600)
            pack.stdout.close()
            err = pack.stderr.read() if pack.stderr else b""
            code = pack.wait(timeout=600)
        finally:
            if pack.poll() is None:
                pack.kill()
        if code != 0 or idx.returncode != 0:
            why = (err or idx.stderr or b"").decode("utf-8", "replace").strip()
            raise GitError(f"could not take the session's commits: {why[-2000:] or 'pack failed'}")
        if not complete():
            raise GitError(f"the session's commit {tip[:12]} refers to objects that are missing or don't match "
                           "their names")


    def worktree_intact(self, name: str) -> bool:
        """Whether worktree ``name``'s ``.git`` file still names the gitdir Workgang created (no refusal raised)."""
        expected = self.expected_gitdir(name)
        if expected is None:
            return False
        try:
            check_linked_worktree(self.worktree_root / name, self.common_dir(), expected)
        except (ValueError, OSError):
            return False
        return True

    def worktree_git(self, cwd: Path | None) -> dict[str, str] | None:
        """The guard in front of every git call in a worktree Workgang manages (C1). Checks that the worktree's
        ``.git`` file still names exactly the gitdir Workgang created and that its back-links are intact, and returns
        ``GIT_DIR``/``GIT_WORK_TREE`` pinned to Workgang's record. Anything else is refused: ``on_tampered`` is told,
        then WorktreeTampered is raised. None when ``cwd`` is not in such a worktree (the primary checkout)."""
        name = self.worktree_name(cwd) if cwd is not None else None
        if name is None:
            return None
        wt = (self.worktree_root / name).resolve()
        dotgit = wt / ".git"
        if not dotgit.exists() and not dotgit.is_symlink():
            raise GitError(f"{wt} is not a git worktree (it has no .git file)")
        expected = self.expected_gitdir(name)
        try:
            if expected is None:
                raise ValueError("git has no record of this worktree in the repository")
            check_linked_worktree(wt, self.common_dir(), expected)
        except (ValueError, OSError) as e:
            detail = str(e)
            if self.on_tampered is not None:
                try:
                    self.on_tampered(name, wt, detail)
                except Exception:   # noqa: BLE001 - the refusal below must happen whatever the handler does
                    pass
            raise WorktreeTampered(name, wt, detail) from None
        return {"GIT_DIR": str(expected), "GIT_WORK_TREE": str(wt)}

    def _clear_stale_lock(self, stderr: str, max_age: float = STALE_LOCK_S) -> bool:
        """Remove the lock named in a "File exists" error when it belongs to a linked worktree's admin folder and is
        older than ``max_age`` seconds (T91). The primary checkout's locks are never touched: you may be using git
        there yourself."""
        m = _LOCK_HELD.search(stderr or "")
        admin = self._worktrees_admin() if m else None
        if not m or admin is None:
            return False
        lock = Path(m.group(1))
        try:
            if admin not in lock.resolve().parents or time.time() - lock.stat().st_mtime < max_age:
                return False
            lock.unlink()
        except OSError:
            return False
        return True

    def clear_worktree_locks(self, wt: Path) -> list[str]:
        """Remove every lock file in a task worktree's admin folder, after the git that held them was killed."""
        admin = self._worktrees_admin()
        pinned = self.worktree_git(wt)     # Workgang's record of the gitdir, never the worktree's say-so (C1)
        gitdir = Path(pinned["GIT_DIR"]) if pinned else None
        if admin is None or gitdir is None or admin not in gitdir.parents:
            return []
        removed = []
        for lock in gitdir.glob("*.lock"):
            try:
                lock.unlink()
                removed.append(lock.name)
            except OSError:
                pass
        return removed

    def out(self, *args: str, cwd: Path | None = None) -> str:
        return self.run(*args, cwd=cwd).stdout.strip()

    # ---- setup --------------------------------------------------------------------------------
    def ensure_ready(self) -> list[str]:
        """Validate the repo; return warnings (empty list = all good)."""
        warnings: list[str] = []
        self.out("rev-parse", "--git-dir")
        if sys.platform == "win32":
            self.run("config", "core.longpaths", "true", check=False)
        if self.run("rev-parse", "--verify", "--quiet", f"refs/heads/{self.main}", check=False).returncode != 0:
            # brand new repo: create an initial commit so worktrees have something to branch from
            if self.run("rev-parse", "--verify", "--quiet", "HEAD", check=False).returncode != 0:
                self.run("checkout", "-B", self.main)
                self.run("commit", "--allow-empty", "-m", "workgang: initial commit")
            else:
                warnings.append(f"main branch '{self.main}' not found")
        if self.current_branch() != self.main:
            warnings.append(f"primary checkout is on '{self.current_branch()}', not '{self.main}'; "
                            f"merges are paused until it is back on '{self.main}'")
        return warnings

    def current_branch(self) -> str:
        return self.run("rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()

    def head(self, ref: str | None = None) -> str:
        return self.out("rev-parse", ref or self.main)

    def worktree_head(self, task_id: str) -> str:
        return self.out("rev-parse", "HEAD", cwd=self.worktree_path(task_id))

    def is_ancestor(self, older: str, newer: str) -> bool:
        return self.run("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0

    # ---- worktrees ----------------------------------------------------------------------------
    def branch(self, task_id: str) -> str:
        return f"{BRANCH_PREFIX}{task_id}"

    def worktree_path(self, task_id: str) -> Path:
        return self.worktree_root / task_id

    def worktree_exists(self, task_id: str) -> bool:
        return (self.worktree_path(task_id) / ".git").exists()

    def create_worktree(self, task_id: str) -> Path:
        path = self.worktree_path(task_id)
        if self.worktree_exists(task_id):
            return path
        self.worktree_root.mkdir(parents=True, exist_ok=True)
        if path.exists():
            # what is left of a worktree deleted by hand (its .git file gone, a few files left): git refuses to
            # add a worktree on a non-empty folder, and nothing in it is reachable from git any more
            shutil.rmtree(path, onerror=_rm_readonly)
        self.run("worktree", "prune", check=False)
        self._gitdirs.pop(task_id, None)
        br = self.branch(task_id)
        if self.run("rev-parse", "--verify", "--quiet", f"refs/heads/{br}", check=False).returncode == 0:
            self.run("worktree", "add", str(path), br)
        else:
            self.run("worktree", "add", "-b", br, str(path), self.main)
        self._record_gitdir(task_id)
        return path

    def remove_worktree(self, task_id: str, delete_branch: bool = True, attempts: int = 5) -> None:
        path = self.worktree_path(task_id)
        if (path / ".git").exists() and not self.worktree_intact(task_id):
            attempts = 0      # git would refuse a redirected worktree (C1): delete the folder, then prune
        for i in range(attempts):
            p = self.run("worktree", "remove", "--force", str(path), check=False)
            if p.returncode == 0 or not path.exists():
                break
            time.sleep(0.5 * (i + 1))   # Windows: a process may still hold a file handle
        if path.exists():
            shutil.rmtree(path, onerror=_rm_readonly)
        self.run("worktree", "prune", check=False)
        self._gitdirs.pop(task_id, None)
        if delete_branch:
            self.delete_branch(task_id)

    def has_branch(self, task_id: str) -> bool:
        return self.ref_exists(f"refs/heads/{self.branch(task_id)}")

    def task_branches(self) -> set[str]:
        """The task ids that have a ``workgang/<id>`` branch (integration branches are not tasks)."""
        out = self.run("for-each-ref", "--format=%(refname)", f"refs/heads/{BRANCH_PREFIX}", check=False).stdout
        prefix = f"refs/heads/{BRANCH_PREFIX}"
        return {ln[len(prefix):] for ln in out.splitlines()
                if ln.startswith(prefix) and "/" not in ln[len(prefix):]}

    def delete_branch(self, task_id: str) -> None:
        self.run("branch", "-D", self.branch(task_id), check=False)

    def prune_orphans(self, live_task_ids: set[str]) -> list[str]:
        removed = []
        if self.worktree_root.exists():
            for d in self.worktree_root.iterdir():
                if d.is_dir() and d.name not in live_task_ids and d.name != INTEGRATION_DIR:
                    self.remove_worktree(d.name, delete_branch=False)
                    removed.append(d.name)
        self.run("worktree", "prune", check=False)
        return removed

    # ---- integration candidates (T19) ---------------------------------------------------------
    def integration_path(self) -> Path:
        return self.worktree_root / INTEGRATION_DIR

    def integration_checkout(self, sha: str) -> Path:
        """Reset the reusable integration worktree to ``sha`` (detached). Ignored files (``.venv``,
        ``node_modules``) stay as a cache; anything else left by an earlier candidate goes."""
        path = self.integration_path()
        if not (path / ".git").exists():
            if path.exists():
                shutil.rmtree(path, onerror=_rm_readonly)
            self.worktree_root.mkdir(parents=True, exist_ok=True)
            self.run("worktree", "prune", check=False)
            self._gitdirs.pop(INTEGRATION_DIR, None)
            self.run("worktree", "add", "--detach", str(path), sha)
            self._record_gitdir(INTEGRATION_DIR)
        for name in ("CHERRY_PICK_HEAD", "sequencer"):
            p = self.run("rev-parse", "--git-path", name, cwd=path, check=False).stdout.strip()
            if p and (Path(p) if Path(p).is_absolute() else path / p).exists():
                self.run("cherry-pick", "--abort", cwd=path, check=False)
                break
        self.run("checkout", "--force", "--detach", sha, cwd=path)
        self.run("clean", "-fd", cwd=path, check=False)
        return path

    def cherry_pick(self, cwd: Path, base: str, tip: str, deterministic: bool = False) -> GateResult:
        """Apply the commits ``base..tip`` on top of ``cwd``'s HEAD, keeping their messages and trailers. A conflict
        is aborted (stage "conflict"); the worktree is back at the HEAD it started from. ``deterministic``: the new
        commits take ``tip``'s committer date, so the same commits on the same HEAD give the same SHAs (T94)."""
        env = None
        if deterministic:
            when = self.run("show", "-s", "--format=%cI", tip, check=False).stdout.strip()
            env = {"GIT_COMMITTER_DATE": when} if when else None
        p = self.run("cherry-pick", "--allow-empty", "--keep-redundant-commits", f"{base}..{tip}", cwd=cwd,
                     check=False, timeout=600, env=env)
        if p.returncode != 0:
            self.run("cherry-pick", "--abort", cwd=cwd, check=False)
            return GateResult(False, "conflict", (p.stdout + p.stderr)[-20_000:])
        return GateResult(True, "ok", p.stdout)

    def patch_id(self, base: str, tip: str) -> str:
        """``git patch-id --stable`` of the diff ``base..tip``: equal for a change and its clean cherry-pick."""
        diff = self.run("diff", "--no-renames", base, tip, check=False).stdout
        if not diff.strip():
            return ""
        p = subprocess.run(["git", "patch-id", "--stable"], cwd=str(self.repo), input=diff, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", check=False)
        return (p.stdout.split() or [""])[0]

    def integration_branch(self, op_id: str) -> str:
        return f"{INTEGRATION_BRANCH_PREFIX}{op_id}"

    def ref_exists(self, ref: str) -> bool:
        return self.run("rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0

    # ---- commits ------------------------------------------------------------------------------
    def commit_all(self, cwd: Path, message: str, task_id: str | None = None) -> bool:
        self.run("add", "-A", cwd=cwd)
        if self.run("diff", "--cached", "--quiet", cwd=cwd, check=False).returncode == 0:
            return False
        msg = message + (f"\n\n{TRAILER}: {task_id}" if task_id else "")
        self.run("commit", "-m", msg, cwd=cwd)
        return True

    def commit_paths_on_main(self, paths: list[Path], message: str) -> bool:
        """Commit the given files in the primary checkout (which must be on main)."""
        if self.current_branch() != self.main:
            raise GitError(f"primary checkout not on {self.main}")
        rel = [str(Path(p).resolve().relative_to(self.repo)) for p in paths]
        if not rel:
            return False
        self.run("add", "--", *rel)
        if self.run("diff", "--cached", "--quiet", "--", *rel, check=False).returncode == 0:
            return False
        self.run("commit", "-m", message, "--", *rel)
        return True

    # ---- inspection ---------------------------------------------------------------------------
    def changed_files(self, task_id: str) -> list[str]:
        br = self.branch(task_id)
        base = self.run("merge-base", self.main, br, check=False).stdout.strip()
        if not base:
            return []
        # both sides of a rename (a file moved into the scope from outside it changed a path outside it too), and
        # names as they are (-z: no quoting of unusual characters), so the scope check sees every path touched
        p = self.run("diff", "--name-only", "--no-renames", "-z", base, br)
        return [f for f in p.stdout.split("\0") if f]

    def diff(self, task_id: str, max_bytes: int = 400_000) -> str:
        br = self.branch(task_id)
        wt = self.worktree_path(task_id)
        base = self.run("merge-base", self.main, br, check=False).stdout.strip()
        if not base:
            return ""
        if wt.exists():   # include uncommitted work in progress
            text = self.run("diff", base, cwd=wt, check=False).stdout
            untracked = self.run("ls-files", "--others", "--exclude-standard", cwd=wt, check=False).stdout.split()
            if untracked:
                text += "\n# untracked: " + ", ".join(untracked) + "\n"
        else:
            text = self.run("diff", base, br, check=False).stdout
        return text[:max_bytes]

    @staticmethod
    def is_docs_only(files: list[str]) -> bool:
        return bool(files) and all(f.endswith(".md") or f.startswith(".workgang/") for f in files)

    def files_between(self, old: str, new: str) -> list[str]:
        """Paths that differ between two commits (both sides of a rename)."""
        p = self.run("diff", "--name-only", "--no-renames", "-z", old, new)
        return [f for f in p.stdout.split("\0") if f]

    def dirty_paths(self, cwd: Path | None = None) -> set[str]:
        """Paths with staged, unstaged or untracked changes in a checkout (the primary one by default)."""
        p = self.run("status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", cwd=cwd)
        return {entry[3:] for entry in p.stdout.split("\0") if len(entry) > 3}

    # ---- merge gate ---------------------------------------------------------------------------
    def rebase_onto_main(self, task_id: str, onto: str | None = None) -> GateResult:
        """Rebase the task's branch onto ``onto`` (a SHA pinned by the caller; main's tip by default)."""
        wt = self.worktree_path(task_id)
        p = self.run("rebase", onto or self.main, cwd=wt, check=False, timeout=600)
        if p.returncode != 0:
            out = p.stdout + p.stderr
            killed = p.returncode < 0 or p.returncode in KILLED_EXIT
            if killed:   # not a conflict: git itself died, leaving its locks and the rebase behind (T91)
                self.clear_worktree_locks(wt)
            self.run("rebase", "--abort", cwd=wt, check=False)
            if killed:
                raise GitError(f"git rebase was killed (exit {p.returncode}); it was aborted and will be retried")
            return GateResult(False, "rebase", out)
        return GateResult(True, "rebase", p.stdout)

    def run_gate(self, task_id: str, commands: list[str], timeout_s: int, confine: Any = None) -> GateResult:
        """Run the gate commands in the task's worktree. ``confine`` (``sandbox.commands.Confinement``) runs them
        under the task's security profile (H1): the restricted environment, or the task's container. Without it
        they run on the host with Workgang's environment (trusted-local)."""
        wt = self.worktree_path(task_id)
        if os.path.lexists(wt / ".git"):
            self.worktree_git(wt)     # C1: no gate command in a worktree whose .git file was redirected
        label = confine.label() if confine is not None else ""
        log = [label] if label else []
        kw: dict[str, Any] = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout_s)
        for cmd in commands:
            try:
                if confine is not None:
                    p = confine.run(cmd, cwd=wt, **kw)
                else:
                    p = procs.run(cmd, cwd=str(wt), shell=True, **kw)
            except subprocess.TimeoutExpired:
                return GateResult(False, "gate", "\n".join(log) + f"\n$ {cmd}\n[timed out after {timeout_s}s]")
            except OSError as e:      # the sandbox can't run, or the command can't start: nothing ran, so no pass
                return GateResult(False, "gate", "\n\n".join([*log, f"$ {cmd}\n[could not run the command: {e}]"]))
            log.append(f"$ {cmd}\n{p.stdout}{p.stderr}".rstrip())
            if p.returncode != 0:
                return GateResult(False, "gate", "\n\n".join(log)[-20_000:])
        return GateResult(True, "gate", "\n\n".join(log)[-5_000:])

    def advance_main(self, new: str, expected_old: str, message: str,
                     after_cas: Callable[[], None] | None = None) -> LandResult:
        """Move main from ``expected_old`` to ``new`` with a compare-and-swap, then bring the primary
        checkout forward the way a fast-forward does. Nothing moves if main is no longer ``expected_old``
        (stage "main_moved") or if the checkout has uncommitted edits to paths the move changes (stage
        "checkout"); uncommitted edits elsewhere are kept. ``after_cas`` runs between the swap and the checkout
        sync (a fault-injection point for crash tests)."""
        if self.current_branch() != self.main:
            return LandResult(False, "merge", f"primary checkout is not on {self.main}")
        current = self.head()
        if current != expected_old:
            return LandResult(False, "main_moved", f"{self.main} is at {current}, expected {expected_old}")
        overlap = sorted(set(self.files_between(expected_old, new)) & self.dirty_paths())
        if overlap:
            return LandResult(False, "checkout",
                              "The primary checkout has uncommitted changes to files this landing changes. "
                              "Commit or stash them, then retry:\n" + "\n".join(f"- {f}" for f in overlap))
        p = self.run("update-ref", "-m", message, f"refs/heads/{self.main}", new, expected_old, check=False)
        if p.returncode != 0:
            current = self.run("rev-parse", self.main, check=False).stdout.strip()
            if current != expected_old:
                return LandResult(False, "main_moved", f"{self.main} is at {current}, expected {expected_old}")
            return LandResult(False, "merge", (p.stderr or p.stdout).strip())
        # main has landed: from here on a failure only leaves the checkout behind
        if after_cas is not None:
            after_cas()
        sync = self.run("read-tree", "-m", "-u", expected_old, new, check=False)
        out = "" if sync.returncode == 0 else (
            f"{self.main} moved to {new[:12]}, but the primary checkout could not be brought forward: "
            f"{(sync.stderr or sync.stdout).strip()}\nStash or commit your changes, then run "
            f"`git read-tree -m -u {expected_old} {new}` in the primary checkout (and `git stash pop`).")
        return LandResult(True, "ok", out, landed_sha=new, checkout_synced=sync.returncode == 0)

    def land(self, task_id: str, validated_sha: str, expected_old: str) -> LandResult:
        """Land exactly ``validated_sha`` (never "whatever the branch points at now") on main, provided
        main is still ``expected_old``, the commit the candidate was validated against. The rollback tag
        ``workgang/pre-<task>`` is set at ``expected_old`` just before the swap and removed again if
        nothing lands."""
        if self.current_branch() != self.main:
            return LandResult(False, "merge", f"primary checkout is not on {self.main}")
        if self.head() != expected_old:   # cheap early check; the swap below is the real one
            return LandResult(False, "main_moved", f"{self.main} is at {self.head()}, expected {expected_old}")
        tag = f"{TAG_PREFIX}{task_id}"
        self.run("tag", "-f", tag, expected_old)
        res = self.advance_main(validated_sha, expected_old, f"workgang: land {task_id}")
        if not res.ok:
            self.run("tag", "-d", tag, check=False)
        return res

    def commits_between(self, base: str, head: str) -> list[dict]:
        """Commits in base..head, oldest first, with per-file line counts."""
        p = self.run("log", "--reverse", "--no-renames", "--format=%x1e%H%x1f%an%x1f%at%x1f%s", "--numstat",
                     f"{base}..{head}", check=False)
        out = []
        for chunk in p.stdout.split("\x1e"):
            chunk = chunk.strip("\n")
            if not chunk:
                continue
            header, _, rest = chunk.partition("\n")
            sha, author, at, subject = (header.split("\x1f") + ["", "", "0", ""])[:4]
            files = []
            for line in rest.splitlines():
                parts = line.split("\t")
                if len(parts) == 3:
                    a, d, path = parts
                    files.append({"path": path, "added": int(a) if a.isdigit() else 0,
                                  "deleted": int(d) if d.isdigit() else 0})
            out.append({"sha": sha, "author": author, "authored_at": float(at or 0), "subject": subject,
                        "files": files, "added": sum(f["added"] for f in files),
                        "deleted": sum(f["deleted"] for f in files)})
        return out

    def push(self, remote: str) -> None:
        self.run("push", remote, self.main, check=False, timeout=600)

    # ---- pull requests (git.land = "pr") -------------------------------------------------------
    def remote_branch_sha(self, task_id: str, remote: str) -> str:
        """The SHA the remote has for the task's branch ("" if it has none). Raises GitError if unreachable."""
        p = self.run("ls-remote", remote, f"refs/heads/{self.branch(task_id)}", timeout=600)
        return p.stdout.split()[0] if p.stdout.strip() else ""

    def push_branch(self, task_id: str, remote: str, sha: str | None = None) -> GateResult:
        """Push ``sha`` (the validated commit; the branch tip by default) to the task's branch on the remote,
        with an explicit lease: the push is refused (stage "push_lease") if someone else pushed to the
        branch since we last looked. An implicit lease would trust a remote-tracking ref a fetch may have
        moved."""
        ref = f"refs/heads/{self.branch(task_id)}"
        try:
            lease = self.remote_branch_sha(task_id, remote)
        except GitError as e:
            return GateResult(False, "push", str(e))
        known = self._last_pushed(task_id)
        if known is not None and lease != known:
            return GateResult(False, "push_lease", f"{ref} on {remote} is at {lease or '(nothing)'}, but Workgang "
                                                   f"last pushed {known}: someone else pushed to it")
        p = self.run("push", f"--force-with-lease={ref}:{lease}", remote, f"{sha or self.branch(task_id)}:{ref}",
                     check=False, timeout=600)
        if p.returncode != 0:
            out = p.stdout + p.stderr
            return GateResult(False, "push_lease" if "stale info" in out else "push", out)
        self.run("config", f"branch.{self.branch(task_id)}.workgang-pushed", sha or self.head(self.branch(task_id)),
                 check=False)
        return GateResult(True, "ok", p.stdout + p.stderr)

    def _last_pushed(self, task_id: str) -> str | None:
        p = self.run("config", "--get", f"branch.{self.branch(task_id)}.workgang-pushed", check=False)
        return p.stdout.strip() if p.returncode == 0 else None

    def sync_main(self, remote: str, after_fetch: Callable[[], None] | None = None) -> tuple[bool, str]:
        """Bring main up to the remote's main (the primary checkout must be on main). Returns (ok, message).
        ``after_fetch`` runs once the fetch succeeded, before main moves (a fault-injection point for crash tests)."""
        p = self.run("fetch", remote, self.main, check=False, timeout=600)
        if p.returncode != 0:
            return False, p.stderr.strip() or p.stdout.strip()
        if after_fetch is not None:
            after_fetch()
        if self.current_branch() != self.main:
            return False, f"primary checkout is not on {self.main}"
        old = self.head()
        target = self.head(f"{remote}/{self.main}")
        if old == target or self.is_ancestor(target, old):
            return True, ""
        if self.is_ancestor(old, target):
            res = self.advance_main(target, old, f"workgang: sync {self.main} from {remote}")
            if res.stage == "main_moved":   # someone committed meanwhile: try once more
                old = self.head()
                if self.is_ancestor(old, target):
                    res = self.advance_main(target, old, f"workgang: sync {self.main} from {remote}")
            return res.ok, res.output
        # Workgang's own record commits (.workgang/) exist only locally: replay them on top of the remote.
        # They then travel to the remote in the next pull request. (git rebase refuses to start over a dirty
        # tree, so it cannot drop uncommitted edits.)
        p = self.run("rebase", f"{remote}/{self.main}", check=False)
        if p.returncode != 0:
            self.run("rebase", "--abort", check=False)
            return False, p.stderr.strip() or p.stdout.strip()
        return True, ""

    def delete_remote_branch(self, task_id: str, remote: str) -> None:
        self.run("push", remote, "--delete", self.branch(task_id), check=False, timeout=300)

    def rollback_tags(self) -> list[dict[str, str]]:
        p = self.run("for-each-ref", "--sort=-creatordate", "--format=%(refname:short)|%(objectname:short)|%(creatordate:iso)",
                     f"refs/tags/{TAG_PREFIX}*", check=False)
        out = []
        for line in p.stdout.splitlines():
            name, sha, date = (line.split("|") + ["", ""])[:3]
            out.append({"tag": name, "sha": sha, "date": date, "task_id": name[len(TAG_PREFIX):]})
        return out

    def tasks_merged_since(self, sha: str) -> list[str]:
        """Task ids (from commit trailers) in main after sha."""
        p = self.run("log", f"{sha}..{self.main}", f"--format=%(trailers:key={TRAILER},valueonly)", check=False)
        return sorted({x.strip() for x in p.stdout.splitlines() if x.strip()})
