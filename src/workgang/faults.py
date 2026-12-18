"""Named fault-injection points for crash tests (design: .workgang/reviews/T2.md, section 9).

The merge gate, rollback, finish steps and reconciliation call :func:`point` at each mutation boundary. Nothing is
armed in a normal run, so a call is one dictionary truth test and returns. Only tests arm points, through
:func:`arm` or :func:`armed`; no configuration key, environment variable or API reaches this module.

An armed point either raises :class:`SimulatedCrash`, a ``BaseException`` so that no ``except Exception`` in the
engine survives it (the process "dies" there, leaving the database and the repository exactly as they are), or,
for the ``*.during`` points, first starts the step's own subprocess and kills it with ``Popen.kill()`` (portable:
no signals, so it behaves the same on Windows), then raises. A crash test arms one point, runs, restarts a new
``Engine`` on the same repository and database, and checks what reconciliation made of it (``tests/test_recovery.py``).
"""
from __future__ import annotations

import contextlib
import subprocess
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

# Every point, in the design's order (section 9), with what has happened when it fires. Extra points the code grew
# later (``checks.before``, ``rollback.before_cas``) sit next to their neighbours. The implementation brings the
# primary checkout forward inside the compare-and-swap call and records the landing afterwards, so
# ``land.after_checkout_sync`` comes before ``land.after_record`` (the design lists them the other way round).
POINTS: dict[str, str] = {
    "op.created": "merge op row written (QUEUED), merge lock not yet taken",
    "prepare.before_commit": "PREPARING recorded, worktree not yet committed",
    "prepare.after_commit": "worktree committed, not yet recorded",
    "prepare.after_fetch": "pull request mode: main updated from the remote, not yet recorded",
    "rebase.before": "REBASING intent recorded, rebase not started",
    "rebase.during": "git stopped with the rebase in progress",
    "rebase.after": "rebased, rebased_sha not yet recorded",
    "gate.before": "VALIDATING intent recorded, gate not started",
    "gate.during": "gate subprocess killed",
    "checks.before": "gate passed, acceptance command checks not yet run",
    "gate.after": "gate passed, verdict not yet recorded",
    "tag.before": "ROLLBACK_POINT_CREATED intent recorded, tag not yet created",
    "tag.after": "rollback tag created, not yet recorded",
    "land.before_cas": "LANDING intent recorded, compare-and-swap not yet run",
    "land.after_cas": "main moved by the compare-and-swap; checkout not synced, nothing recorded (the key case)",
    "land.after_checkout_sync": "main moved and the checkout synced, nothing recorded",
    "land.after_record": "LANDED recorded, ledger not yet written",
    "finish.after_ledger": "ledger written, task not yet done",
    "finish.after_status_done": "task done, spec file not yet committed on main",
    "finish.after_spec_commit": "spec committed on main, worktree not yet removed",
    "finish.during_worktree_removal": "worktree removed, its branch not yet deleted",
    "push.after": "branch pushed, not yet recorded",
    "pr.after_create": "pull request exists, its number not yet recorded",
    "prsync.after_fetch": "pull request merged; remote main fetched, local main not yet moved",
    "prsync.after_cas": "local main moved to the remote's, not yet recorded",
    "rollback.before_cas": "rollback LANDING intent recorded, main not yet moved back",
    "rollback.after_cas": "main moved back, tags and tasks not yet updated",
    "rollback.after_tags": "rollback tags deleted, ledger and tasks not yet updated",
    # integration candidates (T19; .workgang/reviews/T18.md, section 9)
    "integration.after_build": "integration candidate built in the integration worktree, not yet recorded",
    "integration.gate.during": "integration check subprocess killed",
    "integration.after_tags": "rollback tags created for every task in the candidate, not yet recorded",
    "integration.after_cas": "main moved to the candidate (several tasks), nothing recorded (the key case)",
    "integration.after_task_finish": "one task of a landed candidate finished, the next not yet",
    "integration.cleanup.during": "a failed candidate's branch deleted, its logs not yet removed",
    "db.write_fails": "a 'persist after' write fails: the database is behind git",
    "reconcile.after_step": "reconciliation of one open op done, the next not yet started",
}


class SimulatedCrash(BaseException):
    """The process ends at fault point ``point``."""

    def __init__(self, point: str):
        super().__init__(point)
        self.point = point


@dataclass
class _Arm:
    nth: int = 1
    kill: bool = False
    action: Callable[[dict[str, Any]], None] | None = None
    hits: int = 0
    fired: bool = False


_armed: dict[str, _Arm] = {}
_lock = threading.Lock()
fired: list[str] = []   # points that have crashed since the last disarm(), in order


def point(name: str, **ctx: Any) -> None:
    """A fault point. Returns at once unless a test armed ``name``. ``ctx`` describes the step for the ``*.during``
    points: ``argv`` (list, or a shell string) and ``cwd`` of the subprocess, and ``settle``, the seconds it may run
    before it is killed (0: killed as soon as it starts; a subprocess that stops by itself is waited for)."""
    if not _armed:
        return
    with _lock:
        a = _armed.get(name)
        if a is None or a.fired:
            return
        a.hits += 1
        if a.hits < a.nth:
            return
        a.fired = True
        fired.append(name)
    if a.kill:
        _kill(ctx)
    if a.action is not None:
        a.action(ctx)
    raise SimulatedCrash(name)


def _kill(ctx: dict[str, Any]) -> None:
    argv = ctx.get("argv")
    if not argv:
        return
    p = subprocess.Popen(argv, cwd=ctx.get("cwd"), shell=isinstance(argv, str), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        p.wait(timeout=float(ctx.get("settle", 0)))
    if p.poll() is None:
        p.kill()
    p.wait()


def arm(name: str, *, nth: int = 1, kill: bool = False,
        action: Callable[[dict[str, Any]], None] | None = None) -> None:
    """Crash at the ``nth`` time ``name`` is reached (once; re-arm to crash again). ``kill``: start and kill the
    step's subprocess first (the ``*.during`` points). ``action(ctx)`` runs just before the crash."""
    if name not in POINTS:
        raise KeyError(f"unknown fault point {name!r}")
    with _lock:
        _armed[name] = _Arm(nth=nth, kill=kill, action=action)


def disarm(name: str | None = None) -> None:
    """Disarm ``name``, or every point (and forget what fired)."""
    with _lock:
        if name is None:
            _armed.clear()
            fired.clear()
        else:
            _armed.pop(name, None)


def hits(name: str) -> int:
    """How many times the armed point ``name`` was reached."""
    a = _armed.get(name)
    return a.hits if a else 0


@contextlib.contextmanager
def armed(name: str, **kw: Any) -> Iterator[None]:
    """``with faults.armed("land.after_cas"): ...`` arms the point for the block only."""
    arm(name, **kw)
    try:
        yield
    finally:
        disarm(name)
