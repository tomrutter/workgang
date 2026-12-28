"""Gate commands and command acceptance checks under the task's security profile (security finding H1, T117).

Gate commands (``gate.commands``, scoped gate groups), command acceptance checks and integration commands run code
the session wrote (a ``conftest.py``, ``package.json`` scripts, a ``Makefile``). Run on the host with Workgang's own
environment, they would undo the confinement the session had. So they run like the session did:

* ``trusted-local``: as before, on the host with Workgang's whole environment.
* ``restricted``: on the host, with only the environment a restricted session gets (``profiles.filtered_env``: the
  minimal set plus ``security.env``; never the agent's credentials, Workgang's control key or anything else).
* ``sandboxed``: inside the container, through the same run command a session gets (``sandbox.build``: the
  worktree and the shared git directory (read-only, H2) as mounts, ``security.sandbox`` paths, the network
  setting, the environment allowlist). When the sandbox can't run, the command doesn't run either
  (:class:`Unavailable`, an ``OSError``).

Under restricted and sandboxed, the worktree's ``.git`` file is checked against Workgang's record (T115's guard)
before every command (the gate checks it under every profile), and the sandbox's git mounts come from that record,
never from git discovery in the worktree. ``GIT_DIR`` is not exported to the commands: a test suite that creates
repositories of its own (``git init`` in a temporary folder) would then write into the task's git directory. Every
git call Workgang itself makes afterwards is pinned by the guard (``Git.run``).
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from .. import procs
from . import UNAVAILABLE, build, kill, settings_of, status

STRICTNESS = {"trusted-local": 0, "restricted": 1, "sandboxed": 2}


class Unavailable(OSError):
    """A sandboxed command can't run here (no runtime, no image, native Windows, or a tampered worktree)."""


@dataclass
class Confinement:
    """How to run a shell command for a task (or, for integration runs, the project): its ``profile``
    (``profiles.SecurityProfile``) and, for ``sandboxed``, the ``git`` (``gitops.Git``) whose record of the
    worktree gives the container its mounts."""
    profile: Any
    git: Any = None
    task_id: str = ""
    base_env: Mapping[str, str] | None = None      # Workgang's environment (tests pass their own)

    @property
    def name(self) -> str:
        return str(getattr(self.profile, "name", "trusted-local"))

    def label(self) -> str:
        """One line for the gate log saying how the commands ran ("" under trusted-local)."""
        if self.name == "sandboxed":
            return "[sandboxed: commands run in the task's container]"
        if self.name == "restricted":
            return "[restricted: commands run with the restricted environment]"
        return ""

    def env(self) -> dict[str, str] | None:
        """The environment the command sees: None (inherit Workgang's) under trusted-local."""
        from .. import profiles
        if not self.profile.restricted:
            return None
        return profiles.filtered_env(self.profile, base=self.base_env)

    def _guard(self, cwd: Path) -> dict[str, str] | None:
        """T115's check of the worktree's ``.git`` file, and Workgang's record of it (None outside the worktrees
        Workgang manages, and under trusted-local, which keeps today's behaviour)."""
        if not self.profile.restricted or self.git is None or not hasattr(self.git, "worktree_record"):
            return None
        return self.git.worktree_record(Path(cwd))

    def run(self, command: str, *, cwd: Path | str, timeout: float | None, **kw: Any
            ) -> subprocess.CompletedProcess[Any]:
        """``procs.run(command, shell=True, ...)`` under the profile. Raises :class:`Unavailable` when a sandboxed
        command can't be started, and ``subprocess.TimeoutExpired`` (after stopping the container) on a timeout."""
        cwd = Path(cwd)
        try:
            record = self._guard(cwd)
        except Exception as e:  # noqa: BLE001 - WorktreeTampered, GitError: never run in such a worktree
            raise Unavailable(f"refused to run: {e}") from None
        if self.name != "sandboxed":
            env = self.env()
            extra = {"env": env} if env is not None else {}
            return procs.run(command, cwd=str(cwd), shell=True, timeout=timeout, **extra, **kw)
        settings = settings_of(self.profile)
        st = status(settings)
        if not st.available or st.runtime is None:
            raise Unavailable(st.reason or UNAVAILABLE)
        worktree = Path(record["worktree"]) if record else cwd
        common = Path(record["common_dir"]) if record and record.get("common_dir") else None
        try:
            launch = build(st.runtime, settings, ["sh", "-c", command], worktree=worktree, cwd=cwd,
                           env=self.env() or {}, common_dir=common, task_id=self.task_id or "gate",
                           host_env=self.base_env)
        except ValueError as e:
            raise Unavailable(f"{UNAVAILABLE}: {e}") from None
        try:
            return procs.run(launch.argv, cwd=str(cwd), timeout=timeout, env=launch.env, **kw)
        except BaseException:          # a timeout or an interrupt: the runtime client is gone, the container isn't
            kill(launch)
            raise


def strictest(profiles_: Iterable[Any]) -> Any:
    """The most confining of several profiles (``sandboxed`` > ``restricted`` > ``trusted-local``)."""
    return max(profiles_, key=lambda p: STRICTNESS.get(str(getattr(p, "name", "")), 0))


def for_task(config: Any, git: Any, task: Any) -> Confinement:
    """The confinement of ``task``'s gate commands and acceptance checks: its own security profile."""
    from .. import profiles
    return Confinement(profiles.for_task(config, task), git, str(getattr(task, "id", "") or ""))


def for_integration(config: Any, git: Any, tasks: Iterable[Any] = ()) -> Confinement:
    """Integration commands follow the project profile, or the profile of a task in the candidate when that one is
    stricter: the candidate holds every task's code, so a sandboxed task's code never runs unconfined."""
    from .. import profiles
    tasks = [t for t in tasks if t is not None]
    profile = strictest([profiles.for_task(config, None), *(profiles.for_task(config, t) for t in tasks)])
    ids = "-".join(str(getattr(t, "id", "")) for t in tasks[:3])
    return Confinement(profile, git, f"integration-{ids}" if ids else "integration")

