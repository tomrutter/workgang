"""Ledgers: what each Claude session cost, and every commit that landed on main.

Costs carry their provenance (T43, :mod:`workgang.pricing`): each run is ``reported``, ``estimated``,
``unavailable`` or ``local``. Every cost figure :func:`summary` returns has a source label beside it
(``cost_source``, ``total_source``, ``today_source``): one of those four, ``mixed`` for an aggregate of several, or
``none`` when nothing ran. Unknown (``unavailable``) costs are never added into totals as 0: they are counted in
``unavailable_runs`` instead, and a run still going adds no label until it ends. :func:`cost_label` labels any
other figure made of runs (the board and task views, T44). :func:`recalculate` re-prices recorded usage with another
price table.

Areas: costs and commits are attributed to parts of the repo, which is useful in monorepos.
A file's area is the first match of

1. a ``[[gate.scoped]]`` group whose ``paths`` match it (the group's name),
2. ``<root>/<name>`` when the first path segment is one of ``ledger.area_roots``
   (default: packages, apps, libs, services, modules, projects), e.g. ``packages/api``,
3. the top-level directory, e.g. ``src``, or ``(root)`` for files at the top of the repo.

Budgets (T45): :func:`usage` totals a set of runs in every dimension a cap can limit (``BUDGET_DIMENSIONS``): distinct
tasks, dollars, wall-clock minutes, model turns and tokens. For dollar caps a finished run whose cost is unknown is
charged at the dollar allowance it was started with (:func:`charged_usd`), never at $0.
"""
from __future__ import annotations

import json
import time
from collections import defaultdict
from typing import Any

from . import pricing, scopes

DEFAULT_AREA_ROOTS = ["packages", "apps", "libs", "services", "modules", "projects"]
# what caps can limit (T45): each mode cap and daily limit has one key per dimension, ``tasks`` only for modes and days
BUDGET_DIMENSIONS = ("tasks", "usd", "minutes", "turns", "tokens")


class Areas:
    def __init__(self, config: Any):
        self.groups = []
        for g in config.get("gate.scoped") or []:
            paths = scopes.normalise_patterns(g.get("paths") or [])
            if paths:
                self.groups.append((str(g.get("name") or paths[0]), paths))
        self.roots = list(config.get("ledger.area_roots", DEFAULT_AREA_ROOTS) or [])

    def of(self, path: str) -> str:
        path = scopes.norm(path)
        for name, pats in self.groups:
            if any(scopes.matches(path, p) for p in pats):
                return name
        parts = path.split("/")
        if len(parts) == 1:
            return "(root)"
        if parts[0] in self.roots and len(parts) > 2:
            return f"{parts[0]}/{parts[1]}"
        return parts[0]

    def of_scope(self, scope: list[str]) -> list[str]:
        """Areas a write scope points at (for tasks with cost but nothing merged yet)."""
        out = []
        for p in scope:
            prefix = scopes.static_prefix(p)
            if prefix:
                a = self.of(prefix + "/x")
                if a not in out:
                    out.append(a)
        return out


def split_lines(files: list[dict[str, Any]], areas: Areas) -> dict[str, int]:
    """Lines changed per area (each file counts at least 1, so binary files and renames register)."""
    out: dict[str, int] = defaultdict(int)
    for f in files:
        out[areas.of(f["path"])] += max(1, int(f.get("added") or 0) + int(f.get("deleted") or 0))
    return dict(out)


def _sources(runs: list[dict[str, Any]]) -> dict[str, float]:
    """USD per cost source over these runs (an ``unavailable`` run counts with 0, so its label shows). A run that is
    still going has no cost yet, so it adds no label (T44): it isn't ``unavailable`` until it ends without one."""
    out: dict[str, float] = defaultdict(float)
    for r in runs:
        if r.get("ended_at") is None and not r.get("cost_usd"):
            continue
        out[r.get("cost_source") or pricing.UNAVAILABLE] += float(r.get("cost_usd") or 0.0)
    return {k: round(v, 6) for k, v in out.items()}


def _unavailable(runs: list[dict[str, Any]]) -> int:
    return sum(1 for r in runs if (r.get("cost_source") or pricing.UNAVAILABLE) == pricing.UNAVAILABLE
               and r.get("ended_at") is not None)


def cost_label(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """The source label for a figure made of these runs' costs (T44): ``cost_source`` (one of the four, ``mixed``
    or ``none``), USD per source (``cost_sources``), finished runs whose cost is unknown and so not in the figure
    (``unavailable_runs``) and runs still going (``running_runs``), whose cost isn't in it yet."""
    return {"cost_source": pricing.combine(_sources(runs)), "cost_sources": _sources(runs),
            "unavailable_runs": _unavailable(runs), "running_runs": sum(1 for r in runs if r.get("ended_at") is None)}


def _labelled(row: dict[str, Any], sources: dict[str, float]) -> dict[str, Any]:
    row["cost_source"] = pricing.combine(sources)
    row["sources"] = dict(sources)
    return row


def cost_by_area(store: Any, areas: Areas) -> list[dict[str, Any]]:
    """Each task's spend split over the areas it changed (by lines), or over its scope's areas if it
    has merged nothing yet, else '(unattributed)'."""
    lines_by_task: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    commits_by_area: dict[str, int] = defaultdict(int)
    for c in store.commits(limit=100_000):
        for a, n in (c["areas"] or {}).items():
            commits_by_area[a] += 1
            # only the task's own work attracts its cost, not Workgang's bookkeeping commits
            if c["task_id"] and c["kind"] in ("task", "rolled_back"):
                lines_by_task[c["task_id"]][a] += n
    runs_by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in store.runs(limit=100_000):
        runs_by_task[r["task_id"]].append(r)
    totals: dict[str, dict[str, Any]] = {}

    def bucket(a: str) -> dict[str, Any]:
        return totals.setdefault(a, {"area": a, "cost_usd": 0.0, "tasks": set(), "lines": 0,
                                     "commits": commits_by_area.get(a, 0), "sources": defaultdict(float)})

    def attribute(b: dict[str, Any], task_id: str, share: float) -> None:
        for src, usd in _sources(runs_by_task.get(task_id, [])).items():
            b["sources"][src] += usd * share

    for t in store.tasks():
        lines = lines_by_task.get(t.id)
        if lines:
            total = sum(lines.values()) or 1
            for a, n in lines.items():
                b = bucket(a)
                b["cost_usd"] += t.cost_usd * n / total
                b["lines"] += n
                b["tasks"].add(t.id)
                attribute(b, t.id, n / total)
        elif t.cost_usd:
            plan = store.plan(t.plan_id)
            targets = areas.of_scope(t.scope or (plan.scope if plan else [])) or ["(unattributed)"]
            for a in targets:
                b = bucket(a)
                b["cost_usd"] += t.cost_usd / len(targets)
                b["tasks"].add(t.id)
                attribute(b, t.id, 1 / len(targets))
    for a, n in commits_by_area.items():
        bucket(a)
    rows = [_labelled({**b, "tasks": len(b["tasks"])}, {k: round(v, 6) for k, v in b["sources"].items()})
            for b in totals.values()]
    return sorted(rows, key=lambda r: (-r["cost_usd"], -r["lines"], r["area"]))


def summary(store: Any, areas: Areas, days: int = 14) -> dict[str, Any]:
    runs = store.runs(limit=100_000)
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_mode: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in runs:
        by_day[time.strftime("%Y-%m-%d", time.localtime(r["started_at"]))].append(r)
        by_mode[r["mode"] or "?"].append(r)
        by_task[r["task_id"]].append(r)

    def usd(rs: list[dict[str, Any]]) -> float:
        return sum(float(r["cost_usd"] or 0) for r in rs)

    today = time.time()
    day_rows = []
    for i in range(days - 1, -1, -1):
        d = time.strftime("%Y-%m-%d", time.localtime(today - i * 86400))
        day_rows.append(_labelled({"day": d, "cost_usd": round(usd(by_day.get(d, [])), 4)}, _sources(by_day.get(d, []))))
    tasks = sorted(store.tasks(), key=lambda t: -t.cost_usd)
    today_runs = by_day.get(time.strftime("%Y-%m-%d"), [])
    total_sources, today_sources = _sources(runs), _sources(today_runs)
    return {
        "total_usd": usd(runs),
        "total_source": pricing.combine(total_sources),
        "total_sources": total_sources,
        "today_usd": usd(today_runs),
        "today_source": pricing.combine(today_sources),
        "today_sources": today_sources,
        "unavailable_runs": _unavailable(runs),
        "today_unavailable_runs": _unavailable(today_runs),
        "running_runs": sum(1 for r in runs if r.get("ended_at") is None),
        "sessions": len({r["session_id"] for r in runs if r["session_id"]}),
        "runs": len(runs),
        "by_day": day_rows,
        "by_mode": [_labelled({"mode": m, "cost_usd": usd(rs)}, _sources(rs))
                    for m, rs in sorted(by_mode.items(), key=lambda x: -usd(x[1]))],
        "by_area": cost_by_area(store, areas),
        "by_task": [_labelled({"id": t.id, "title": t.title, "status": str(t.status), "cost_usd": t.cost_usd},
                              _sources(by_task.get(t.id, [])))
                    for t in tasks if t.cost_usd][:15],
        "recent_runs": runs[:40],
    }


def recalculate(store: Any, table: "pricing.PriceTable | None" = None) -> dict[str, Any]:
    """Re-price every run that recorded tokens with ``table`` (default: the bundled one). Each run's estimate,
    price version and time are replaced; an ``estimated`` run's cost (and its task's total) follows the new estimate.
    Reported, local and unavailable figures never change. Returns what changed."""
    table = table or pricing.bundled()
    now = time.time()
    repriced, delta = 0, 0.0
    with store.transaction():
        for r in store.runs(limit=1_000_000):
            if r.get("cost_source") == pricing.LOCAL:
                continue
            tokens = {k: int(r.get(k) or 0) for k in pricing.TOKEN_FIELDS}
            est = table.estimate(r.get("model") or "", tokens)
            if est is None and not r.get("price_version"):
                continue          # never priced and still can't be
            delta += store.reprice_run(r["id"], est, table.version if est is not None else "", now)
            repriced += 1
    return {"price_version": table.version, "runs": repriced, "delta_usd": round(delta, 6)}


def run_tokens(r: dict[str, Any]) -> int:
    """Every token a run's model processed, as recorded (cached reads and writes included); 0 when not reported."""
    return sum(int(r.get(k) or 0) for k in pricing.TOKEN_FIELDS)


def run_minutes(r: dict[str, Any], now: float | None = None) -> float:
    """A run's wall-clock time in minutes; a run still going counts up to ``now``."""
    end = r.get("ended_at")
    end = float(end) if end is not None else (time.time() if now is None else now)
    return max(0.0, end - float(r.get("started_at") or end)) / 60.0


def charged_usd(r: dict[str, Any], fallback: float | None = None) -> float | None:
    """What a run counts for against dollar caps (T45). A known cost (reported, estimated, local) counts as itself.
    An unknown one counts as the dollar allowance the run was started with (``budget_usd``): the most it was allowed
    to spend, except a run ``interrupted`` because Workgang itself stopped, which counts as nothing. A run started with no allowance (no dollar cap applied then) counts as ``fallback``; None means there
    is nothing to charge it at, and callers treat the cap it falls under as reached."""
    if r.get("cost_usd") is not None:
        return float(r["cost_usd"])
    if r.get("cost_source") == pricing.LOCAL:
        return 0.0
    if r.get("result") == "interrupted":
        # Workgang itself stopped (crash, kill, restart) before the backend could report: the session's spend so far
        # is lost with it. Charging the whole allowance here would let one crash use up a day's unattended budget,
        # so such a run counts as nothing; the restarted session is charged as usual.
        return 0.0
    if r.get("budget_usd") is not None:
        return float(r["budget_usd"])
    return fallback


def usage(runs: list[dict[str, Any]], now: float | None = None, fallback_usd: float | None = None) -> dict[str, Any]:
    """These runs' use of every budget dimension (T45).

    ``usd`` is the figure dollar caps compare against: known costs plus the charge of each finished run whose cost is
    unknown (:func:`charged_usd`); ``known_usd`` leaves those out. ``unknown_runs`` counts finished runs with an unknown
    cost and ``uncharged_runs`` the ones among them with nothing to charge them at. A run still going has no cost yet:
    its own allowance is enforced while it runs and its cost counts once it ends. ``minutes`` includes runs still
    going, up to ``now``; ``turns`` and ``tokens`` are what the finished runs recorded."""
    now = time.time() if now is None else now
    tasks: set[str] = set()
    out: dict[str, Any] = {"usd": 0.0, "known_usd": 0.0, "unknown_runs": 0, "unknown_usd": 0.0, "uncharged_runs": 0,
                           "minutes": 0.0, "turns": 0, "tokens": 0}
    for r in runs:
        if r.get("task_id"):
            tasks.add(r["task_id"])
        out["minutes"] += run_minutes(r, now)
        out["turns"] += int(r.get("turns") or 0)
        out["tokens"] += run_tokens(r)
        if r.get("cost_usd") is not None:
            out["known_usd"] += float(r["cost_usd"])
            continue
        if r.get("ended_at") is None or r.get("cost_source") == pricing.LOCAL:
            continue
        out["unknown_runs"] += 1
        c = charged_usd(r, fallback_usd)
        if c is None:
            out["uncharged_runs"] += 1
        else:
            out["unknown_usd"] += c
    out["tasks"] = len(tasks)
    out["usd"] = out["known_usd"] + out["unknown_usd"]
    out["minutes"] = round(out["minutes"], 4)
    return out


def dumps(o: Any) -> str:
    return json.dumps(o, default=str)
