"""DAG utilities: validation, readiness, critical path and progress."""
from __future__ import annotations

from . import contracts
from .models import Status, Task


class CycleError(ValueError):
    pass


def validate(tasks: list[Task]) -> None:
    """Raise CycleError if dependencies (``depends_on`` and the implicit ``consumes:`` edges) form a cycle,
    ValueError on unknown deps."""
    ids = {t.id for t in tasks}
    graph = contracts.edges(tasks)
    for t in tasks:
        for d in t.depends_on:
            if d not in ids:
                raise ValueError(f"task {t.id} depends on unknown task {d}")
    WHITE, GREY, BLACK = 0, 1, 2
    colour = {i: WHITE for i in ids}

    def visit(n: str, path: list[str]) -> None:
        colour[n] = GREY
        for m in graph[n]:
            if colour[m] == GREY:
                raise CycleError(" -> ".join([*path, n, m]))
            if colour[m] == WHITE:
                visit(m, [*path, n])
        colour[n] = BLACK

    for i in ids:
        if colour[i] == WHITE:
            visit(i, [])


def dependants(tasks: list[Task]) -> dict[str, list[str]]:
    """Task -> the tasks that depend on it, through ``depends_on`` or by consuming a contract it produces."""
    out: dict[str, list[str]] = {t.id: [] for t in tasks}
    for tid, deps in contracts.edges(tasks).items():
        for d in deps:
            out.setdefault(d, []).append(tid)
    return out


def ancestors(tasks: list[Task]) -> dict[str, frozenset[str]]:
    """Every task each task (transitively) depends on. Two unfinished tasks may run at the same time exactly when
    neither is among the other's ancestors. Unknown dependencies are ignored; call ``validate`` first for cycles."""
    by_id = {t.id: t for t in tasks}
    graph = contracts.edges(tasks)
    memo: dict[str, frozenset[str]] = {}

    def up(tid: str, path: frozenset[str]) -> frozenset[str]:
        if tid in memo:
            return memo[tid]
        out: set[str] = set()
        for d in graph[tid]:
            if d in by_id and d not in path:
                out.add(d)
                out |= up(d, path | {tid})
        memo[tid] = frozenset(out)
        return memo[tid]

    return {t.id: up(t.id, frozenset()) for t in tasks}


def critical_path_lengths(tasks: list[Task]) -> dict[str, float]:
    """Longest estimate-weighted chain of not-yet-finished work starting at each task (inclusive). A cycle (hand-written
    specs that ``validate`` would refuse; sync only warns) is cut where it closes rather than recursing forever."""
    by_id = {t.id: t for t in tasks}
    deps = dependants(tasks)
    memo: dict[str, float] = {}

    def length(tid: str, path: frozenset[str]) -> float:
        if tid in memo:
            return memo[tid]
        t = by_id[tid]
        own = 0.0 if t.status in (Status.DONE, Status.REJECTED, Status.CANCELLED) else t.estimate
        memo[tid] = own + max((length(c, path | {tid}) for c in deps.get(tid, []) if c in by_id and c not in path
                               and c != tid), default=0.0)
        return memo[tid]

    return {t.id: length(t.id, frozenset()) for t in tasks}


FINISHED = (Status.DONE, Status.REJECTED, Status.CANCELLED)


def downstream_counts(tasks: list[Task]) -> dict[str, int]:
    """How many unfinished tasks (transitively) wait on each task: the work finishing it helps unblock."""
    by_id = {t.id: t for t in tasks}
    deps = dependants(tasks)

    memo: dict[str, frozenset[str]] = {}

    def below(tid: str, path: frozenset[str]) -> frozenset[str]:   # ``path``: cut a cycle where it closes
        if tid in memo:
            return memo[tid]
        out: set[str] = set()
        for c in deps.get(tid, []):
            if c in by_id and by_id[c].status not in FINISHED:
                out.add(c)
            if c not in path and c != tid:
                out |= below(c, path | {tid})
        memo[tid] = frozenset(out)
        return memo[tid]

    return {t.id: len(below(t.id, frozenset()) - {t.id}) for t in tasks}


def deps_satisfied(task: Task, by_id: dict[str, Task], published: dict[str, str] | set[str] | None = None) -> bool:
    """Every ``depends_on`` task is done, and every consumed contract is ready: on main (``published``, the
    consumed paths found there; ``None`` = unknown) or produced by tasks that are all done (T26)."""
    if not all(d in by_id and by_id[d].status == Status.DONE for d in task.depends_on):
        return False
    return not contracts.waiting(task, by_id, published)


def blocked_by_rejection(task: Task, by_id: dict[str, Task],
                         published: dict[str, str] | set[str] | None = None) -> list[str]:
    """Dependencies that were rejected or cancelled, including the producer of a contract that is not ready."""
    dead = (Status.REJECTED, Status.CANCELLED)
    out = [d for d in task.depends_on if d in by_id and by_id[d].status in dead]
    for p in contracts.waiting(task, by_id, published):
        for t in by_id.values():
            if t.status in dead and p in contracts.paths(t) and t.id not in out and t.id != task.id:
                out.append(t.id)
    return out


def progress(tasks: list[Task]) -> dict[str, float]:
    live = [t for t in tasks if t.status not in (Status.REJECTED, Status.CANCELLED, Status.DRAFT)]
    total = sum(t.estimate for t in live) or 0.0
    done = sum(t.estimate for t in live if t.status == Status.DONE)
    counts: dict[str, int] = {}
    for t in tasks:
        counts[str(t.status)] = counts.get(str(t.status), 0) + 1
    return {"done": done, "total": total, "fraction": (done / total) if total else 0.0, "counts": counts}
