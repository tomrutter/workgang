"""Ledgers: what each Claude session cost, and every commit that landed on main.

Areas: costs and commits are attributed to parts of the repo, which is useful in monorepos.
A file's area is the first match of

1. a ``[[gate.scoped]]`` group whose ``paths`` match it (the group's name),
2. ``<root>/<name>`` when the first path segment is one of ``ledger.area_roots``
   (default: packages, apps, libs, services, modules, projects), e.g. ``packages/api``,
3. the top-level directory, e.g. ``src``, or ``(root)`` for files at the top of the repo.
"""
from __future__ import annotations

import json
import time
from collections import defaultdict
from typing import Any

from . import scopes

DEFAULT_AREA_ROOTS = ["packages", "apps", "libs", "services", "modules", "projects"]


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
    totals: dict[str, dict[str, Any]] = {}

    def bucket(a: str) -> dict[str, Any]:
        return totals.setdefault(a, {"area": a, "cost_usd": 0.0, "tasks": set(), "lines": 0,
                                     "commits": commits_by_area.get(a, 0)})

    for t in store.tasks():
        lines = lines_by_task.get(t.id)
        if lines:
            total = sum(lines.values()) or 1
            for a, n in lines.items():
                b = bucket(a)
                b["cost_usd"] += t.cost_usd * n / total
                b["lines"] += n
                b["tasks"].add(t.id)
        elif t.cost_usd:
            plan = store.plan(t.plan_id)
            targets = areas.of_scope(t.scope or (plan.scope if plan else [])) or ["(unattributed)"]
            for a in targets:
                b = bucket(a)
                b["cost_usd"] += t.cost_usd / len(targets)
                b["tasks"].add(t.id)
    for a, n in commits_by_area.items():
        bucket(a)
    rows = [{**b, "tasks": len(b["tasks"])} for b in totals.values()]
    return sorted(rows, key=lambda r: (-r["cost_usd"], -r["lines"], r["area"]))


def summary(store: Any, areas: Areas, days: int = 14) -> dict[str, Any]:
    runs = store.runs(limit=100_000)
    by_day: dict[str, float] = defaultdict(float)
    by_mode: dict[str, float] = defaultdict(float)
    for r in runs:
        day = time.strftime("%Y-%m-%d", time.localtime(r["started_at"]))
        by_day[day] += r["cost_usd"] or 0
        by_mode[r["mode"] or "?"] += r["cost_usd"] or 0
    today = time.time()
    day_rows = []
    for i in range(days - 1, -1, -1):
        d = time.strftime("%Y-%m-%d", time.localtime(today - i * 86400))
        day_rows.append({"day": d, "cost_usd": round(by_day.get(d, 0.0), 4)})
    tasks = sorted(store.tasks(), key=lambda t: -t.cost_usd)
    return {
        "total_usd": sum(r["cost_usd"] or 0 for r in runs),
        "today_usd": by_day.get(time.strftime("%Y-%m-%d"), 0.0),
        "sessions": len({r["session_id"] for r in runs if r["session_id"]}),
        "runs": len(runs),
        "by_day": day_rows,
        "by_mode": [{"mode": m, "cost_usd": v} for m, v in sorted(by_mode.items(), key=lambda x: -x[1])],
        "by_area": cost_by_area(store, areas),
        "by_task": [{"id": t.id, "title": t.title, "status": str(t.status), "cost_usd": t.cost_usd}
                    for t in tasks if t.cost_usd][:15],
        "recent_runs": runs[:40],
    }


def dumps(o: Any) -> str:
    return json.dumps(o, default=str)
