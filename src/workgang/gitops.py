"""Git operations: worktrees per task, commits, the merge gate and rollback.

Everything shells out to ``git`` (more predictable on Windows than a binding library). All calls
are synchronous; the engine runs them in a worker thread under a single merge lock.

Convention: the managed repo's primary checkout stays on the main branch. Workgang commits spec and
decision files there and fast-forwards it after each merged task. Sessions only ever work in their
own worktree on branch ``workgang/<task-id>``.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

BRANCH_PREFIX = "workgang/"
TAG_PREFIX = "workgang/pre-"
TRAILER = "Workgang-Task"


class GitError(RuntimeError):
    pass


@dataclass
class GateResult:
    ok: bool
    stage: str      # "rebase" | "gate" | "merge" | "ok"
    output: str


def _rm_readonly(func, path, _exc):  # Windows: git objects are read-only
    os.chmod(path, stat.S_IWRITE)
    func(path)


class Git:
    def __init__(self, repo: Path, main_branch: str = "main", worktree_root: Path | None = None):
        self.repo = Path(repo).resolve()
        self.main = main_branch
        self.worktree_root = Path(worktree_root) if worktree_root else (
            Path.home() / ".workgang" / "worktrees" / self.repo.name)

    # ---- plumbing -----------------------------------------------------------------------------
    def run(self, *args: str, cwd: Path | None = None, check: bool = True,
            timeout: float | None = 300) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true"}
        p = subprocess.run(["git", *args], cwd=str(cwd or self.repo), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=env, timeout=timeout)
        if check and p.returncode != 0:
            raise GitError(f"git {' '.join(args)} failed ({p.returncode}): {p.stderr.strip() or p.stdout.strip()}")
        return p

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
        self.run("worktree", "prune", check=False)
        br = self.branch(task_id)
        if self.run("rev-parse", "--verify", "--quiet", f"refs/heads/{br}", check=False).returncode == 0:
            self.run("worktree", "add", str(path), br)
        else:
            self.run("worktree", "add", "-b", br, str(path), self.main)
        return path

    def remove_worktree(self, task_id: str, delete_branch: bool = True, attempts: int = 5) -> None:
        path = self.worktree_path(task_id)
        for i in range(attempts):
            p = self.run("worktree", "remove", "--force", str(path), check=False)
            if p.returncode == 0 or not path.exists():
                break
            time.sleep(0.5 * (i + 1))   # Windows: a process may still hold a file handle
        if path.exists():
            shutil.rmtree(path, onerror=_rm_readonly)
        self.run("worktree", "prune", check=False)
        if delete_branch:
            self.run("branch", "-D", self.branch(task_id), check=False)

    def prune_orphans(self, live_task_ids: set[str]) -> list[str]:
        removed = []
        if self.worktree_root.exists():
            for d in self.worktree_root.iterdir():
                if d.is_dir() and d.name not in live_task_ids:
                    self.remove_worktree(d.name, delete_branch=False)
                    removed.append(d.name)
        self.run("worktree", "prune", check=False)
        return removed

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
        return [f for f in self.out("diff", "--name-only", base, br).splitlines() if f]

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

    # ---- merge gate ---------------------------------------------------------------------------
    def rebase_onto_main(self, task_id: str) -> GateResult:
        wt = self.worktree_path(task_id)
        p = self.run("rebase", self.main, cwd=wt, check=False, timeout=600)
        if p.returncode != 0:
            out = p.stdout + p.stderr
            self.run("rebase", "--abort", cwd=wt, check=False)
            return GateResult(False, "rebase", out)
        return GateResult(True, "rebase", p.stdout)

    def run_gate(self, task_id: str, commands: list[str], timeout_s: int) -> GateResult:
        wt = self.worktree_path(task_id)
        log = []
        for cmd in commands:
            try:
                p = subprocess.run(cmd, cwd=str(wt), shell=True, capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=timeout_s)
            except subprocess.TimeoutExpired:
                return GateResult(False, "gate", "\n".join(log) + f"\n$ {cmd}\n[timed out after {timeout_s}s]")
            log.append(f"$ {cmd}\n{p.stdout}{p.stderr}".rstrip())
            if p.returncode != 0:
                return GateResult(False, "gate", "\n\n".join(log)[-20_000:])
        return GateResult(True, "gate", "\n\n".join(log)[-5_000:])

    def tag_and_merge(self, task_id: str) -> GateResult:
        if self.current_branch() != self.main:
            return GateResult(False, "merge", f"primary checkout is not on {self.main}")
        tag = f"{TAG_PREFIX}{task_id}"
        self.run("tag", "-f", tag, self.main)
        p = self.run("merge", "--ff-only", self.branch(task_id), check=False)
        if p.returncode != 0:
            return GateResult(False, "merge", p.stdout + p.stderr)
        return GateResult(True, "ok", p.stdout)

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
    def push_branch(self, task_id: str, remote: str) -> GateResult:
        """Push the task's branch (rebased, so with a lease rather than a plain force)."""
        p = self.run("push", "--force-with-lease", "-u", remote, f"{self.branch(task_id)}:{self.branch(task_id)}",
                     check=False, timeout=600)
        if p.returncode != 0:
            return GateResult(False, "push", p.stdout + p.stderr)
        return GateResult(True, "ok", p.stdout + p.stderr)

    def sync_main(self, remote: str) -> tuple[bool, str]:
        """Fast-forward main from the remote (the primary checkout must be on main). Returns (ok, message)."""
        p = self.run("fetch", remote, self.main, check=False, timeout=600)
        if p.returncode != 0:
            return False, p.stderr.strip() or p.stdout.strip()
        if self.current_branch() != self.main:
            return False, f"primary checkout is not on {self.main}"
        p = self.run("merge", "--ff-only", f"{remote}/{self.main}", check=False)
        if p.returncode == 0:
            return True, ""
        # Workgang's own record commits (.workgang/) exist only locally: replay them on top of the remote.
        # They then travel to the remote in the next pull request.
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

    def rollback(self, task_id: str) -> str:
        """Reset main to just before task_id was merged. Returns the commit reset to."""
        if self.current_branch() != self.main:
            raise GitError(f"primary checkout not on {self.main}")
        tag = f"{TAG_PREFIX}{task_id}"
        sha = self.out("rev-parse", tag)
        self.run("reset", "--hard", sha)
        return sha

    def tasks_merged_since(self, sha: str) -> list[str]:
        """Task ids (from commit trailers) in main after sha."""
        p = self.run("log", f"{sha}..{self.main}", f"--format=%(trailers:key={TRAILER},valueonly)", check=False)
        return sorted({x.strip() for x in p.stdout.splitlines() if x.strip()})
