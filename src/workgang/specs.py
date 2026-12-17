"""Markdown spec files (YAML front matter) for goals, plans and tasks.

Layout inside the managed repo::

    .workgang/goals/G1.md
    .workgang/plans/P1/plan.md
    .workgang/plans/P1/tasks/T1.md

Files are the source of truth for *spec* fields (title, kind, deps, body ...). Runtime state lives
in SQLite. A task's outcome is written back into its file under ``## Outcome`` when it finishes, so
the repo carries a durable record of what was done and decided.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from .models import Goal, Kind, Plan, Task
from .scopes import normalise_patterns

FM = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.S)
OUTCOME_HDR = "\n## Outcome\n"


def parse(text: str) -> tuple[dict[str, Any], str]:
    m = FM.match(text)
    if not m:
        return {}, text
    meta = yaml.safe_load(m.group(1)) or {}
    return meta, m.group(2)


def render(meta: dict[str, Any], body: str) -> str:
    fm = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{fm}\n---\n\n{body.strip()}\n"


def workgang_dir(repo: Path) -> Path:
    return repo / ".workgang"


def goal_path(repo: Path, goal_id: str) -> Path:
    return workgang_dir(repo) / "goals" / f"{goal_id}.md"


def plan_path(repo: Path, plan_id: str) -> Path:
    return workgang_dir(repo) / "plans" / plan_id / "plan.md"


def task_path(repo: Path, plan_id: str, task_id: str) -> Path:
    return workgang_dir(repo) / "plans" / plan_id / "tasks" / f"{task_id}.md"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def write_goal(repo: Path, g: Goal) -> Path:
    return _write(goal_path(repo, g.id), render({"id": g.id, "title": g.title}, g.body))


def write_plan(repo: Path, p: Plan) -> Path:
    meta: dict[str, Any] = {"id": p.id, "goal": p.goal_id, "title": p.title, "priority": p.priority}
    if p.scope:
        meta["scope"] = list(p.scope)
    return _write(plan_path(repo, p.id), render(meta, p.body))


def write_task(repo: Path, t: Task) -> Path:
    meta: dict[str, Any] = {"id": t.id, "title": t.title, "kind": str(t.kind)}
    if t.depends_on:
        meta["depends_on"] = list(t.depends_on)
    if t.priority:
        meta["priority"] = t.priority
    if t.estimate != 1.0:
        meta["estimate"] = t.estimate
    if t.scope:
        meta["scope"] = list(t.scope)
    for k in ("model", "effort", "agent"):
        if getattr(t, k):
            meta[k] = getattr(t, k)
    body = t.body.strip()
    if t.outcome:
        body += f"\n{OUTCOME_HDR}\n{t.outcome.strip()}\n"
    return _write(task_path(repo, t.plan_id, t.id), render(meta, body))


def _split_outcome(body: str) -> tuple[str, str]:
    idx = body.find(OUTCOME_HDR.strip())
    if idx == -1:
        return body.strip(), ""
    return body[:idx].strip(), body[idx + len(OUTCOME_HDR.strip()):].strip()


def load_all(repo: Path) -> tuple[list[Goal], list[Plan], list[Task]]:
    root = workgang_dir(repo)
    goals: list[Goal] = []
    plans: list[Plan] = []
    tasks: list[Task] = []
    for f in sorted((root / "goals").glob("*.md")):
        meta, body = parse(f.read_text(encoding="utf-8"))
        goals.append(Goal(str(meta.get("id", f.stem)), str(meta.get("title", f.stem)), body.strip()))
    for f in sorted((root / "plans").glob("*/plan.md")):
        meta, body = parse(f.read_text(encoding="utf-8"))
        pid = str(meta.get("id", f.parent.name))
        plans.append(Plan(pid, str(meta.get("goal", "")), str(meta.get("title", pid)), body.strip(),
                          int(meta.get("priority", 0) or 0), normalise_patterns(meta.get("scope"))))
    for f in sorted((root / "plans").glob("*/tasks/*.md")):
        meta, body = parse(f.read_text(encoding="utf-8"))
        spec, outcome = _split_outcome(body)
        try:
            kind = Kind(str(meta.get("kind", "build")))
        except ValueError:
            kind = Kind.BUILD
        deps = meta.get("depends_on") or []
        if isinstance(deps, str):
            deps = [d.strip() for d in deps.split(",") if d.strip()]
        tasks.append(Task(id=str(meta.get("id", f.stem)), plan_id=f.parent.parent.name,
                          title=str(meta.get("title", f.stem)), kind=kind, body=spec,
                          depends_on=[str(d) for d in deps], priority=int(meta.get("priority", 0) or 0),
                          estimate=float(meta.get("estimate", 1.0) or 1.0), outcome=outcome,
                          scope=normalise_patterns(meta.get("scope")),
                          model=str(meta.get("model") or ""), effort=str(meta.get("effort") or ""),
                          agent=str(meta.get("agent") or "")))
    return goals, plans, tasks


def numeric_suffix(ident: str) -> int:
    m = re.search(r"(\d+)$", ident)
    return int(m.group(1)) if m else 0
