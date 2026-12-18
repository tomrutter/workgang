"""DAG utilities: validation, readiness, critical path and progress."""
from __future__ import annotations

from functools import lru_cache

from .models import Status, Task


class CycleError(ValueError):
    pass


def validate(tasks: list[Task]) -> None:
    """Raise CycleError if dependencies form a cycle, ValueError on unknown deps."""
    ids = {t.id for t in tasks}
    graph = {t.id: list(t.depends_on) for t in tasks}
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
    out: dict[str, list[str]] = {t.id: [] for t in tasks}
    for t in tasks:
        for d in t.depends_on:
            out.setdefault(d, []).append(t.id)
    return out


def ancestors(tasks: list[Task]) -> dict[str, frozenset[str]]:
    """Every task each task (transitively) depends on. Two unfinished tasks may run at the same time exactly when
    neither is among the other's ancestors. Unknown dependencies are ignored; call ``validate`` first for cycles."""
    by_id = {t.id: t for t in tasks}
    memo: dict[str, frozenset[str]] = {}

    def up(tid: str, path: frozenset[str]) -> frozenset[str]:
        if tid in memo:
            return memo[tid]
        out: set[str] = set()
        for d in by_id[tid].depends_on:
            if d in by_id and d not in path:
                out.add(d)
                out |= up(d, path | {tid})
        memo[tid] = frozenset(out)
        return memo[tid]

    return {t.id: up(t.id, frozenset()) for t in tasks}


def critical_path_lengths(tasks: list[Task]) -> dict[str, float]:
    """Longest estimate-weighted chain of not-yet-finished work starting at each task (inclusive)."""
    by_id = {t.id: t for t in tasks}
    deps = dependants(tasks)

    @lru_cache(maxsize=None)
    def length(tid: str) -> float:
        t = by_id[tid]
        own = 0.0 if t.status in (Status.DONE, Status.REJECTED, Status.CANCELLED) else t.estimate
        return own + max((length(c) for c in deps.get(tid, [])), default=0.0)

    return {t.id: length(t.id) for t in tasks}


FINISHED = (Status.DONE, Status.REJECTED, Status.CANCELLED)


def downstream_counts(tasks: list[Task]) -> dict[str, int]:
    """How many unfinished tasks (transitively) wait on each task: the work finishing it helps unblock."""
    by_id = {t.id: t for t in tasks}
    deps = dependants(tasks)

    @lru_cache(maxsize=None)
    def below(tid: str) -> frozenset[str]:
        out: set[str] = set()
        for c in deps.get(tid, []):
            if c in by_id and by_id[c].status not in FINISHED:
                out.add(c)
            out |= below(c)
        return frozenset(out)

    return {t.id: len(below(t.id)) for t in tasks}


def deps_satisfied(task: Task, by_id: dict[str, Task]) -> bool:
    return all(d in by_id and by_id[d].status == Status.DONE for d in task.depends_on)


def blocked_by_rejection(task: Task, by_id: dict[str, Task]) -> list[str]:
    return [d for d in task.depends_on if d in by_id and by_id[d].status in (Status.REJECTED, Status.CANCELLED)]


def progress(tasks: list[Task]) -> dict[str, float]:
    live = [t for t in tasks if t.status not in (Status.REJECTED, Status.CANCELLED, Status.DRAFT)]
    total = sum(t.estimate for t in live) or 0.0
    done = sum(t.estimate for t in live if t.status == Status.DONE)
    counts: dict[str, int] = {}
    for t in tasks:
        counts[str(t.status)] = counts.get(str(t.status), 0) + 1
    return {"done": done, "total": total, "fraction": (done / total) if total else 0.0, "counts": counts}
