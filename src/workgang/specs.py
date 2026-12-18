"""Markdown spec files (YAML front matter) for goals, plans and tasks.

Layout inside the managed repo::

    .workgang/goals/G1.md
    .workgang/plans/P1/plan.md
    .workgang/plans/P1/tasks/T1.md

Files are the source of truth for *spec* fields (title, kind, deps, body ...). Runtime state lives
in SQLite. A task's outcome is written back into its file under ``## Outcome`` when it finishes, so
the repo carries a durable record of what was done and decided.

Every file Workgang writes carries ``schema: <n>`` in its front matter (``schema = <n>`` in
``config.toml``). A file without it is schema 0, the format of Workgang 0.1.0. Older files are still
read; ``workgang upgrade`` (see :mod:`workgang.upgrade`) rewrites them. Files newer than
:data:`SCHEMA_VERSION` are refused.
"""
from __future__ import annotations

import datetime as _dt
import re
from pathlib import Path
from typing import Any

import yaml

from .models import (  # noqa: F401  (acceptance helpers are re-exported for callers of specs)
    ACCEPTANCE_KINDS,
    Goal,
    Kind,
    Plan,
    Task,
    acceptance_warnings,
    check_version,
    normalise_acceptance,
    normalise_actuals,
    normalise_sizing,
    sizing_front_matter,
)
from .contracts import normalise_consumes, normalise_produces, produces_front_matter, validate_task
from .scopes import normalise_patterns

# The .workgang/ file format this Workgang writes and understands. Bump it only together with a new
# migration in upgrade.MIGRATIONS (see docs/compatibility.md). 2: task files may carry ``acceptance:`` (T14)
# and ``produces:`` / ``consumes:`` contracts (T26), and sizing metadata (``size``, ``uncertainty``, ``risk``,
# ``expected_files``) with recorded ``actual:`` figures (T24); both folded into 2 before it was released.
SCHEMA_VERSION = 2

FM = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.S)
OUTCOME_HDR = "\n## Outcome\n"


class SchemaError(ValueError):
    """A .workgang/ file is in a format this Workgang cannot read."""


def schema_of(meta: dict[str, Any], where: str = "") -> int:
    """The schema version recorded in a file's metadata (0 when absent)."""
    raw = meta.get("schema", 0) if isinstance(meta, dict) else 0
    if raw is None or raw == "":
        return 0
    try:
        if isinstance(raw, bool):
            raise ValueError
        value = int(raw)
    except (TypeError, ValueError):
        raise SchemaError(f"{where or 'file'}: schema must be a whole number, not {raw!r}") from None
    if value < 0:
        raise SchemaError(f"{where or 'file'}: schema must not be negative ({value})")
    return value


def check_readable(meta: dict[str, Any], where: str) -> int:
    """Return the file's schema, refusing one newer than this Workgang understands."""
    value = schema_of(meta, where)
    if value > SCHEMA_VERSION:
        raise SchemaError(too_new_message(where, value))
    return value


def too_new_message(where: str, value: int) -> str:
    return (f"{where} uses .workgang/ schema {value}, but this Workgang understands schema "
            f"{SCHEMA_VERSION} at most. Upgrade Workgang (pip install -U workgang) to work on this project.")


def normalise_deadline(value: Any) -> str:
    """A task deadline as stored: ``""`` (none), ``YYYY-MM-DD`` or an ISO date-time. Raises ValueError.

    YAML reads an unquoted ``2027-01-31`` as a date, so date and datetime objects are accepted too.
    """
    if value is None or value == "":
        return ""
    if isinstance(value, _dt.datetime):
        text = value.isoformat(timespec="minutes" if not value.second else "seconds")
    elif isinstance(value, _dt.date):
        text = value.isoformat()
    else:
        text = str(value).strip()
    if text and deadline_ts(text) is None:
        raise ValueError(f"deadline must be an ISO date (2027-01-31) or date-time (2027-01-31T17:00), not {value!r}")
    return text


def deadline_ts(text: str) -> float | None:
    """The moment a deadline passes, as a timestamp; None when there is none or it does not parse.

    A bare date is due at the end of that day (local time); a date-time without a zone is local time.
    """
    text = (text or "").strip()
    if not text:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            day = _dt.date.fromisoformat(text)
            return _dt.datetime.combine(day + _dt.timedelta(days=1), _dt.time()).timestamp()
        return _dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def acceptance_front_matter(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Checks as written to a task file: canonical key order, empty description and command left out."""
    out = []
    for c in checks:
        item: dict[str, Any] = {"id": c["id"]}
        if c.get("description"):
            item["description"] = c["description"]
        item["kind"] = c["kind"]
        if c.get("command"):
            item["command"] = c["command"]
        item["required"] = bool(c["required"])
        out.append(item)
    return out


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
    return _write(goal_path(repo, g.id), render({"schema": SCHEMA_VERSION, "id": g.id, "title": g.title}, g.body))


def write_plan(repo: Path, p: Plan) -> Path:
    meta: dict[str, Any] = {"schema": SCHEMA_VERSION, "id": p.id, "goal": p.goal_id, "title": p.title,
                            "priority": p.priority}
    if p.scope:
        meta["scope"] = list(p.scope)
    return _write(plan_path(repo, p.id), render(meta, p.body))


def write_task(repo: Path, t: Task) -> Path:
    meta: dict[str, Any] = {"schema": SCHEMA_VERSION, "id": t.id, "title": t.title, "kind": str(t.kind)}
    if t.depends_on:
        meta["depends_on"] = list(t.depends_on)
    if t.priority:
        meta["priority"] = t.priority
    if t.estimate != 1.0:
        meta["estimate"] = t.estimate
    meta.update(sizing_front_matter(t.sizing))
    if t.actuals:
        meta["actual"] = dict(t.actuals)   # next to the estimate: what the finished task took (T24)
    if t.scope:
        meta["scope"] = list(t.scope)
    for k in ("model", "effort", "agent", "deadline"):
        if getattr(t, k):
            meta[k] = getattr(t, k)
    if t.acceptance:
        meta["acceptance"] = acceptance_front_matter(t.acceptance)
    if t.produces:
        meta["produces"] = produces_front_matter(t.produces)
    if t.consumes:
        meta["consumes"] = list(t.consumes)
    body = t.body.strip()
    if t.outcome:
        body += f"\n{OUTCOME_HDR}\n{t.outcome.strip()}\n"
    return _write(task_path(repo, t.plan_id, t.id), render(meta, body))


def _split_outcome(body: str) -> tuple[str, str]:
    idx = body.find(OUTCOME_HDR.strip())
    if idx == -1:
        return body.strip(), ""
    return body[:idx].strip(), body[idx + len(OUTCOME_HDR.strip()):].strip()


def _read(f: Path, repo: Path) -> tuple[dict[str, Any], str]:
    meta, body = parse(f.read_text(encoding="utf-8"))
    try:
        where = f.relative_to(repo).as_posix()
    except ValueError:
        where = str(f)
    check_readable(meta, where)
    return meta, body


def load_all(repo: Path) -> tuple[list[Goal], list[Plan], list[Task]]:
    root = workgang_dir(repo)
    goals: list[Goal] = []
    plans: list[Plan] = []
    tasks: list[Task] = []
    for f in sorted((root / "goals").glob("*.md")):
        meta, body = _read(f, repo)
        goals.append(Goal(str(meta.get("id", f.stem)), str(meta.get("title", f.stem)), body.strip()))
    for f in sorted((root / "plans").glob("*/plan.md")):
        meta, body = _read(f, repo)
        pid = str(meta.get("id", f.parent.name))
        plans.append(Plan(pid, str(meta.get("goal", "")), str(meta.get("title", pid)), body.strip(),
                          int(meta.get("priority", 0) or 0), normalise_patterns(meta.get("scope"))))
    for f in sorted((root / "plans").glob("*/tasks/*.md")):
        meta, body = _read(f, repo)
        spec, outcome = _split_outcome(body)
        try:
            kind = Kind(str(meta.get("kind", "build")))
        except ValueError:
            kind = Kind.BUILD
        try:
            deadline = normalise_deadline(meta.get("deadline"))
        except ValueError:
            deadline = str(meta.get("deadline"))  # kept as written; the scheduler ignores it, sync warns
        try:
            acceptance = normalise_acceptance(meta.get("acceptance"))
            produces = normalise_produces(meta.get("produces"))
            consumes = normalise_consumes(meta.get("consumes"))
            validate_task(produces, acceptance)
            sizing = normalise_sizing(meta)
        except ValueError as e:
            where = f.relative_to(repo).as_posix() if f.is_relative_to(repo) else str(f)
            raise ValueError(f"{where}: {e}") from None
        deps = meta.get("depends_on") or []
        if isinstance(deps, str):
            deps = [d.strip() for d in deps.split(",") if d.strip()]
        tasks.append(Task(id=str(meta.get("id", f.stem)), plan_id=f.parent.parent.name,
                          title=str(meta.get("title", f.stem)), kind=kind, body=spec,
                          depends_on=[str(d) for d in deps], priority=int(meta.get("priority", 0) or 0),
                          estimate=float(meta.get("estimate", 1.0) or 1.0), outcome=outcome,
                          scope=normalise_patterns(meta.get("scope")),
                          model=str(meta.get("model") or ""), effort=str(meta.get("effort") or ""),
                          agent=str(meta.get("agent") or ""), deadline=deadline,
                          acceptance=acceptance, produces=produces, consumes=consumes, sizing=sizing,
                          actuals=normalise_actuals(meta.get("actual"))))
    return goals, plans, tasks


def numeric_suffix(ident: str) -> int:
    m = re.search(r"(\d+)$", ident)
    return int(m.group(1)) if m else 0
