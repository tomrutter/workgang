"""Deterministic checks on a proposed (or existing) plan, run before the user approves it (T21).

``lint(tasks)`` returns :class:`Finding` objects, each an ``error`` or a ``warning`` about one task (or a set
of tasks). Errors block plan approval unless the person approving overrides them explicitly (the engine logs
the override); warnings are advice.

The rules, by id (see :data:`RULES`):

- ``deps.unknown`` / ``deps.cycle`` (error): every dependency exists; no cycles (``dag.validate``).
- ``acceptance.missing`` (error): a build task has no acceptance checks and no "Acceptance criteria" prose.
- ``acceptance.prose`` (warning): only prose criteria, no structured ``acceptance:`` checks (T13/T14).
- ``acceptance.command`` (warning): structured checks, but no ``command`` check (``models.acceptance_warnings``).
- ``scope.missing`` (error): a build task has no write scope (its own or its plan's) and no ``Scope reason:``.
- ``scope.overlap`` (warning): two build tasks that could run at the same time have overlapping scopes and
  no dependency between them.
- ``external.signal`` (error): an external task does not say how anyone knows it is complete.
- ``external.owner`` (warning): an external task names no owner, so it defaults to whoever answers the inbox.
- ``size.estimate`` / ``size.scope`` (warning): a large estimate, or a broad write scope.
- ``size.large`` / ``size.uncertain`` / ``size.risk`` / ``size.files`` / ``size.outside`` (warning, T24): a size
  above ``[lint] max_size``; high uncertainty with no spike before it (an ancestor that is a grill or review task,
  or whose title says "spike"); high risk with no human or review acceptance check; more ``expected_files`` than
  ``[lint] max_expected_files``; expected files outside the write scope.
- ``contract.producer`` / ``contract.producers`` / ``contract.scope`` / ``contract.self`` (error): a consumed path
  no task produces, a path with several producers, a produced path outside the producer's write scope, a task
  consuming its own contract (decision T25; see :mod:`workgang.contracts`).

Fields that have no front-matter key yet are read from lines in the task body, so they survive every
round trip through the task files without a schema change: ``Scope reason: ...``, ``Owner: ...``,
``Done when: ...`` (also ``Completion signal:``) and ``Lint allow: ...``. The planner's ``propose_tasks`` accepts them
as ``scope_reason``, ``owner``, ``done_when`` and ``lint_allow`` and the engine writes them into the body.

Overriding warnings (T24): a ``Lint allow: size.large, scope.overlap: why`` line lists the warning rules (or whole
families, such as ``size``) a task accepts, before an optional ``:`` and reason. Those warnings are left out for that
task. Errors can't be allowed this way; they still need an explicit override when the plan is approved.

Lint is a pure function of the tasks, so other stages can build on it: a critique session (T22) can be shown
the findings, per-task approval (T23) can lint just the drafts being accepted (``subjects``), and sizing
metadata (T24) adds rules to :data:`RULES`.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import contracts, dag, scopes
from .models import SIZES, TERMINAL, Kind, Task, acceptance_warnings

ERROR = "error"
WARNING = "warning"


@dataclass(frozen=True)
class Finding:
    rule: str                    # stable id, e.g. "scope.missing"
    severity: str                # "error" or "warning"
    message: str                 # one sentence for the user
    task: str = ""               # the task it is about ("" for plan-wide findings such as a cycle)
    related: tuple[str, ...] = ()  # other tasks involved (the other side of an overlap, a cycle's members)
    hint: str = ""               # how to fix it

    def to_dict(self) -> dict[str, Any]:
        return {"rule": self.rule, "severity": self.severity, "message": self.message, "task": self.task,
                "related": list(self.related), "hint": self.hint}


@dataclass(frozen=True)
class Limits:
    max_estimate: float = 2.0        # warn above this (estimates are relative; 1 = typical, planners aim for < 2)
    max_scope_patterns: int = 8      # warn when a task's scope lists more patterns than this
    max_size: str = "m"              # warn on a ``size`` above this (l and xl by default)
    max_expected_files: int = 20     # warn when a task expects to change more files than this

    @classmethod
    def from_config(cls, get: Callable[[str, Any], Any]) -> Limits:
        """From ``[lint]`` in config.toml (``max_estimate``, ``max_scope_patterns``, ``max_size``,
        ``max_expected_files``); defaults otherwise."""
        d = cls()
        try:
            size = str(get("lint.max_size", d.max_size) or d.max_size).strip().lower()
            return cls(max_estimate=float(get("lint.max_estimate", d.max_estimate)),
                       max_scope_patterns=int(get("lint.max_scope_patterns", d.max_scope_patterns)),
                       max_size=size if size in SIZES else d.max_size,
                       max_expected_files=int(get("lint.max_expected_files", d.max_expected_files)))
        except (TypeError, ValueError):
            return d


@dataclass
class Context:
    """What a rule sees: the tasks being linted (``subjects``) and every task they live beside."""
    subjects: list[Task]
    everything: list[Task]                       # subjects + context tasks
    plan_scopes: dict[str, list[str]] = field(default_factory=dict)
    limits: Limits = field(default_factory=Limits)

    def scope_of(self, t: Task) -> list[str]:
        """The write scope that applies: the task's own, else its plan's default."""
        return list(t.scope) or list(self.plan_scopes.get(t.plan_id, []))


# ==== body fields =============================================================================
_FIELD = re.compile(r"^[ \t]*(?:[-*][ \t]+)?(?:\*\*|__)?([A-Za-z][A-Za-z _-]{1,30}?)(?:\*\*|__)?[ \t]*:"
                    r"(?:\*\*|__)?[ \t]*(.*?)[ \t]*$", re.MULTILINE)
FIELD_NAMES = {
    "scope_reason": ("scope reason",),
    "owner": ("owner",),
    "done_when": ("done when", "completion signal", "signal"),
    "lint_allow": ("lint allow", "lint override", "allow lint"),
}
FIELD_LABELS = {"scope_reason": "Scope reason", "owner": "Owner", "done_when": "Done when",
                "lint_allow": "Lint allow"}


def body_field(body: str, name: str) -> str:
    """The value of a ``Label: value`` line in a task body (``name`` is a key of FIELD_NAMES); "" if absent."""
    wanted = FIELD_NAMES[name]
    for m in _FIELD.finditer(body or ""):
        label = re.sub(r"[_-]", " ", m.group(1)).strip().lower()
        if label in wanted and m.group(2).strip():
            return m.group(2).strip()
    return ""


def with_body_fields(body: str, fields: dict[str, Any]) -> str:
    """``body`` with ``Scope reason:`` / ``Owner:`` / ``Done when:`` lines added for the given values (keys of
    FIELD_NAMES), skipping any the body already has."""
    lines = []
    for key, label in FIELD_LABELS.items():
        value = " ".join(str(fields.get(key) or "").split())
        if value and not body_field(body, key):
            lines.append(f"{label}: {value}")
    if not lines:
        return body
    return (body.rstrip() + "\n\n" if body.strip() else "") + "\n".join(lines)


_PROSE_ACCEPTANCE = re.compile(r"^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*|__)?acceptance(?:[ \t]+(?:criteria|checks|tests))?"
                               r"(?:\*\*|__)?[ \t]*:?[ \t]*(?:\*\*|__)?[ \t]*$", re.IGNORECASE | re.MULTILINE)


def has_prose_acceptance(body: str) -> bool:
    """Whether the body has an "Acceptance criteria" heading or label line."""
    return bool(_PROSE_ACCEPTANCE.search(body or ""))


# ==== rules ===================================================================================
Rule = Callable[[Context], Iterable[Finding]]


def _ids(tasks: Sequence[Task]) -> set[str]:
    return {t.id for t in tasks}


def rule_deps(ctx: Context) -> Iterable[Finding]:
    ids = _ids(ctx.everything)
    for t in ctx.subjects:
        for d in t.depends_on:
            if d not in ids:
                yield Finding("deps.unknown", ERROR, f"{t.id} depends on {d}, which does not exist", t.id, (d,),
                              "fix the dependency or add the missing task")
            elif d == t.id:
                yield Finding("deps.cycle", ERROR, f"{t.id} depends on itself", t.id, (t.id,),
                              "remove the self-dependency")
    known = [Task(**{**x.__dict__, "depends_on": [d for d in x.depends_on if d in ids and d != x.id]})
             for x in ctx.everything]
    try:
        dag.validate(known)
    except dag.CycleError as e:
        members = tuple(dict.fromkeys(str(e).split(" -> ")))
        mine = _ids(ctx.subjects)
        yield Finding("deps.cycle", ERROR, f"dependency cycle: {e}", next((m for m in members if m in mine), ""),
                      members, "break the cycle by removing one of these dependencies")


def rule_acceptance(ctx: Context) -> Iterable[Finding]:
    for t in ctx.subjects:
        if t.kind != Kind.BUILD:
            continue
        if t.acceptance:
            for w in acceptance_warnings(t.kind, t.acceptance):
                yield Finding("acceptance.command", WARNING, f"{t.id}: {w.split(';')[0]}", t.id,
                              hint=w.split(";", 1)[1].strip() if ";" in w else "")
        elif has_prose_acceptance(t.body):
            yield Finding("acceptance.prose", WARNING, f"{t.id} has acceptance criteria only as prose", t.id,
                          hint="add structured acceptance checks, with at least one command check, so the merge "
                               "gate can verify them")
        else:
            yield Finding("acceptance.missing", ERROR, f"{t.id} is a build task with no acceptance criteria", t.id,
                          hint="add acceptance checks (e.g. {id: tests, kind: command, command: 'python -m pytest "
                               "-q'}) or an 'Acceptance criteria' section")


def rule_scope(ctx: Context) -> Iterable[Finding]:
    for t in ctx.subjects:
        if t.kind == Kind.BUILD and not ctx.scope_of(t) and not body_field(t.body, "scope_reason"):
            yield Finding("scope.missing", ERROR, f"{t.id} is a build task with no write scope", t.id,
                          hint="give it a scope (glob patterns it may change), or say why it needs none with a "
                               "'Scope reason:' line (scope_reason in propose_tasks)")


def rule_overlap(ctx: Context) -> Iterable[Finding]:
    live = [t for t in ctx.everything if t.status not in TERMINAL and t.kind == Kind.BUILD and ctx.scope_of(t)]
    known = _ids(ctx.everything)
    clean = [Task(**{**x.__dict__, "depends_on": [d for d in x.depends_on if d in known]}) for x in ctx.everything]
    try:
        above = dag.ancestors(clean)
    except RecursionError:   # pragma: no cover - pathological depth
        return
    mine = _ids(ctx.subjects)
    for i, a in enumerate(live):
        for b in live[i + 1:]:
            if a.id not in mine and b.id not in mine:
                continue
            if a.id in above.get(b.id, ()) or b.id in above.get(a.id, ()):
                continue
            sa, sb = ctx.scope_of(a), ctx.scope_of(b)
            if scopes.overlap(sa, sb):
                first, second = (a, b) if a.id in mine else (b, a)
                yield Finding("scope.overlap", WARNING,
                              f"{first.id} and {second.id} could run at the same time and their scopes overlap "
                              f"({', '.join(sa if first is a else sb)} / {', '.join(sb if first is a else sa)})",
                              first.id, (second.id,),
                              "add a dependency between them, or narrow the scopes so they don't overlap")


def rule_external(ctx: Context) -> Iterable[Finding]:
    for t in ctx.subjects:
        if t.kind != Kind.EXTERNAL:
            continue
        if not body_field(t.body, "done_when") and not t.acceptance and not has_prose_acceptance(t.body):
            yield Finding("external.signal", ERROR, f"{t.id} is an external task with no completion signal", t.id,
                          hint="say how anyone knows it is complete with a 'Done when:' line (done_when in "
                               "propose_tasks) or acceptance criteria")
        if not body_field(t.body, "owner"):
            yield Finding("external.owner", WARNING, f"{t.id} is an external task with no named owner", t.id,
                          hint="add an 'Owner:' line (owner in propose_tasks); otherwise it falls to whoever "
                               "answers the inbox")


def rule_size(ctx: Context) -> Iterable[Finding]:
    lim = ctx.limits
    for t in ctx.subjects:
        if t.estimate > lim.max_estimate:
            yield Finding("size.estimate", WARNING, f"{t.id} has a large estimate ({t.estimate:g} > "
                          f"{lim.max_estimate:g})", t.id, hint="split it into smaller tasks")
        if t.kind != Kind.BUILD:
            continue
        own = list(t.scope)
        broad = [p for p in own if not scopes.static_prefix(p)]
        if broad:
            yield Finding("size.scope", WARNING, f"{t.id} has a broad write scope ({', '.join(broad)}), which "
                          "overlaps every other scoped task", t.id,
                          hint="start each pattern with a directory, e.g. 'packages/api/**'")
        elif len(own) > lim.max_scope_patterns:
            yield Finding("size.scope", WARNING, f"{t.id} has a broad write scope ({len(own)} patterns > "
                          f"{lim.max_scope_patterns})", t.id, hint="split it, or group the paths under fewer patterns")


def _has_spike(t: Task, by_id: dict[str, Task], above: dict[str, frozenset[str]]) -> bool:
    for a in above.get(t.id, ()):
        dep = by_id.get(a)
        if dep is not None and (dep.kind in (Kind.GRILL, Kind.REVIEW) or "spike" in dep.title.lower()):
            return True
    return False


def rule_sizing(ctx: Context) -> Iterable[Finding]:
    """Sizing and uncertainty metadata (T24)."""
    lim = ctx.limits
    sized = [t for t in ctx.subjects if t.sizing]
    if not sized:
        return
    known = _ids(ctx.everything)
    clean = [Task(**{**x.__dict__, "depends_on": [d for d in x.depends_on if d in known and d != x.id]})
             for x in ctx.everything]
    try:
        above = dag.ancestors(clean)
    except RecursionError:   # pragma: no cover - pathological depth
        above = {}
    by_id = {x.id: x for x in ctx.everything}
    for t in sized:
        sz = t.sizing
        size = sz.get("size", "")
        if size in SIZES and SIZES.index(size) > SIZES.index(lim.max_size):
            yield Finding("size.large", WARNING, f"{t.id} is sized {size.upper()} (above {lim.max_size.upper()})",
                          t.id, hint="split it into smaller tasks, or accept it with a 'Lint allow: size.large' line")
        if sz.get("uncertainty") == "high" and t.kind == Kind.BUILD and not _has_spike(t, by_id, above):
            yield Finding("size.uncertain", WARNING, f"{t.id} has high uncertainty and no spike before it", t.id,
                          hint="add a spike (a grill or review task, or a short 'Spike: ...' task) that it depends "
                               "on, to settle the approach first")
        if sz.get("risk") == "high" and t.kind == Kind.BUILD and not any(
                c.get("kind") in ("human", "review") for c in t.acceptance):
            yield Finding("size.risk", WARNING, f"{t.id} is high risk and has no human or review acceptance check",
                          t.id, hint="add an acceptance check of kind 'human' (or 'review') so a person looks "
                                     "before it lands")
        files = list(sz.get("expected_files") or [])
        if len(files) > lim.max_expected_files:
            yield Finding("size.files", WARNING, f"{t.id} expects to change {len(files)} files (> "
                          f"{lim.max_expected_files})", t.id, hint="split it, or group the paths under fewer globs")
        scope = ctx.scope_of(t)
        if files and scope:
            out = [f for f in files if not (scopes.overlap([f], scope) if any(c in f for c in "*?[")
                                            else scopes.in_scope(f, scope))]
            if out:
                yield Finding("size.outside", WARNING, f"{t.id} expects to change files outside its write scope "
                              f"({', '.join(out[:5])}{', ...' if len(out) > 5 else ''})", t.id,
                              hint="widen the scope, or correct expected_files")


def allowed_rules(t: Task) -> set[str]:
    """Rule ids or families (``size``) the task's ``Lint allow:`` line accepts; the text after a ``:`` (or a dash
    or parenthesis) is the reason."""
    value = body_field(t.body, "lint_allow")
    if not value:
        return set()
    head = re.split(r":|\(|\s[-\u2013\u2014]\s", value, maxsplit=1)[0]
    families = {r.split(".")[0] for r in RULES}
    return {tok for tok in re.findall(r"[a-z]+(?:\.[a-z_]+)?", head.lower()) if tok in RULES or tok in families}


def _allowed(f: Finding, by_id: dict[str, Task]) -> bool:
    if f.severity != WARNING or f.task not in by_id:
        return False
    allow = allowed_rules(by_id[f.task])
    return bool(allow) and (f.rule in allow or f.rule.split(".")[0] in allow)


def rule_contracts(ctx: Context) -> Iterable[Finding]:
    for rule, tid, related, message, hint in contracts.lint(ctx.subjects, ctx.everything, ctx.scope_of):
        yield Finding(rule, ERROR, message, tid, related, hint)


# Rule id -> what it checks. Ordered as reported.
RULES: dict[str, str] = {
    "deps.unknown": "every dependency exists",
    "deps.cycle": "dependencies form no cycle",
    "acceptance.missing": "every build task has acceptance criteria",
    "acceptance.prose": "build tasks have structured acceptance checks, not only prose",
    "acceptance.command": "build tasks have at least one command acceptance check",
    "scope.missing": "every build task has a write scope or a scope reason",
    "scope.overlap": "tasks that can run at the same time don't have overlapping scopes",
    "external.signal": "external tasks say how anyone knows they are complete",
    "external.owner": "external tasks name an owner",
    "size.estimate": "estimates are not large",
    "size.scope": "write scopes are not broad",
    "size.large": "tasks are not sized above the limit",
    "size.uncertain": "high-uncertainty build tasks have a spike before them",
    "size.risk": "high-risk build tasks have a human or review check",
    "size.files": "tasks don't expect to change too many files",
    "size.outside": "expected files are inside the write scope",
    "contract.producer": "every consumed contract has a producer",
    "contract.producers": "every contract has exactly one producer",
    "contract.scope": "produced contracts are inside the producer's write scope",
    "contract.self": "no task consumes its own contract",
}
CHECKS: list[Rule] = [rule_deps, rule_acceptance, rule_scope, rule_overlap, rule_external, rule_size,
                      rule_sizing, rule_contracts]


def lint(subjects: Sequence[Task], context: Sequence[Task] = (), plan_scopes: dict[str, list[str]] | None = None,
         limits: Limits | None = None, checks: Sequence[Rule] | None = None) -> list[Finding]:
    """Findings for ``subjects``. ``context`` holds the other tasks they sit beside (already approved work, other
    plans): used to resolve dependencies and to spot overlapping scopes, but not reported on by themselves.
    Tasks in a terminal status are never treated as running at the same time as anything. A warning about a task
    whose ``Lint allow:`` line accepts that rule is left out (T24)."""
    ids = _ids(subjects)
    ctx = Context(list(subjects), [*subjects, *[t for t in context if t.id not in ids]], plan_scopes or {},
                  limits or Limits())
    by_id = {t.id: t for t in ctx.subjects}
    found = [f for check in (checks or CHECKS) for f in check(ctx) if not _allowed(f, by_id)]
    order = {r: i for i, r in enumerate(RULES)}
    return sorted(found, key=lambda f: (f.severity != ERROR, order.get(f.rule, len(order)), _sort_id(f.task)))


def _sort_id(tid: str) -> tuple[str, int]:
    m = re.match(r"(.*?)(\d+)$", tid)
    return (m.group(1), int(m.group(2))) if m else (tid, 0)


def errors(findings: Iterable[Finding]) -> list[Finding]:
    return [f for f in findings if f.severity == ERROR]


def report(findings: Sequence[Finding]) -> dict[str, Any]:
    """JSON form, as stored on a plan review inbox item and returned by the API."""
    n_err = len(errors(findings))
    return {"ok": n_err == 0, "errors": n_err, "warnings": len(findings) - n_err,
            "findings": [f.to_dict() for f in findings]}


def render(findings: Sequence[Finding]) -> str:
    """Plain text for the CLI and for agents: one finding per line, then a summary."""
    lines = []
    for f in findings:
        lines.append(f"{f.severity:<7} {f.rule:<18} {f.message}")
        if f.hint:
            lines.append(f"{'':<27}fix: {f.hint}")
    n_err = len(errors(findings))
    lines.append(f"{n_err} error(s), {len(findings) - n_err} warning(s)")
    return "\n".join(lines)


def for_target(tasks: Sequence[Task], target: str = "", plans: Sequence[Any] = (),
               limits: Limits | None = None) -> list[Finding]:
    """Lint what ``workgang lint [target]`` names: ``""`` every plan, a plan id, a goal id (all its plans), or a
    task id (that task; for a planning task, its drafts). Tasks in a terminal status are only context: finished
    work is history, not something to approve. Raises KeyError for an unknown target."""
    target = target.strip()
    plan_scopes = {p.id: list(p.scope) for p in plans}
    live = [t for t in tasks if t.status not in TERMINAL]
    if not target:
        subjects = live
    elif any(p.id == target for p in plans) or any(t.plan_id == target for t in tasks):
        subjects = [t for t in live if t.plan_id == target]
    elif any(getattr(p, "goal_id", "") == target for p in plans):
        mine = {p.id for p in plans if p.goal_id == target}
        subjects = [t for t in live if t.plan_id in mine]
    elif (one := next((t for t in tasks if t.id == target), None)) is not None:
        subjects = [one]
    else:
        raise KeyError(target)
    ids = _ids(subjects)
    return lint(subjects, [t for t in tasks if t.id not in ids], plan_scopes, limits)
