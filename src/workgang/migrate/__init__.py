"""`workgang migrate`: bring a repository's existing plans and tasks into Workgang.

Two halves, so Claude Code is only used where judgement is needed:

1. Local Python (:mod:`.formats`) detects and parses the structured formats people already use with
   Claude Code and similar tools: Task Master, Backlog.md, spec-kit, Kiro, superpowers plans, Matt
   Pocock's ``.scratch`` issues, CCPM epics, BMAD stories, ``.claude/plans`` todo lists, TODO-style
   checklists and, on request, open GitHub issues. These become plans and tasks directly, with their
   dependencies; work already finished in the source is listed for context but not imported.
2. Prose (roadmaps, PRDs, free-form plans) becomes one Workgang *planning task* per source. When it
   runs, a Claude Code session reads those files and proposes draft tasks, which you approve in the
   usual review step before anything is built.

Only the second half needs an agent. ``--no-claude`` (or a configuration where no agent session can start)
skips the prose: those files are listed but not handed off, so a later run picks them up.

Migration is additive: source files are never changed or deleted, and ``.workgang/migrated.json``
remembers what was imported, so running it again only brings in what is new.
"""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import specs
from ..models import Goal, Kind, Plan
from .formats import DETECTORS, join
from .model import MPlan, MTask, Source

if TYPE_CHECKING:
    from ..engine import Engine

__all__ = ["DETECTORS", "Applied", "Inventory", "MPlan", "MTask", "Source", "agent_problem", "apply",
           "github_issues", "inventory", "prose_skip_reason", "render", "serving"]

MANIFEST = "migrated.json"
GOAL_TITLE = "Migrate existing work"


# ---- GitHub issues (opt-in: needs gh and the network) ---------------------------------------------
_BLOCKED = re.compile(r"\b(?:blocked\s+by|depends\s+on|after)\s*:?\s*((?:#\d+[\s,and&]*)+)", re.I)
LABEL_KINDS = {"ready-for-human": "external", "needs-info": "grill", "question": "grill", "documentation": "build"}
SKIP_LABELS = {"wontfix", "won't fix", "duplicate", "invalid"}


def github_issues(repo: Path, run: Callable[[list[str]], str] | None = None, limit: int = 500) -> list[Source]:
    """Open issues of the repo's GitHub remote, through ``gh``. "Blocked by #N" / "Depends on #N" lines
    become dependencies; Matt Pocock's triage labels pick the task kind (``ready-for-human`` is an
    external task, ``needs-info`` a grill); ``wontfix``/``duplicate`` issues are skipped."""
    if run is None:
        from ..github import GitHubCli
        cli = GitHubCli(repo)

        def run(args: list[str]) -> str:
            return cli._run(*args)
    raw = run(["issue", "list", "--state", "open", "--limit", str(limit), "--json", "number,title,body,labels,url"])
    issues = json.loads(raw or "[]")
    plan = MPlan("github", "GitHub issues", ref="GitHub issues")
    numbers = {int(i["number"]) for i in issues}
    for i in sorted(issues, key=lambda x: int(x["number"])):
        labels = {str(lb.get("name", "")).lower() for lb in i.get("labels") or []}
        if labels & SKIP_LABELS:
            continue
        body = str(i.get("body") or "")
        deps = sorted({int(n) for m in _BLOCKED.finditer(body) for n in re.findall(r"#(\d+)", m.group(1))}
                      & numbers - {int(i["number"])})
        kind = next((LABEL_KINDS[lb] for lb in labels if lb in LABEL_KINDS), "build")
        pri = 2 if labels & {"p0", "p1", "priority: high", "high priority", "urgent"} else 0
        plan.tasks.append(MTask(f"github:{i['number']}", f"{i['title']} (#{i['number']})",
                                join(body, f"GitHub issue #{i['number']}: {i.get('url', '')}" +
                                     (f"\nLabels: {', '.join(sorted(labels))}" if labels else "")),
                                [f"github:{d}" for d in deps], kind=kind, priority=pri, ref=str(i.get("url", ""))))
    return [Source("github", "GitHub issues", ["GitHub issues"], plans=[plan] if plan.tasks else [])]


# ---- inventory -----------------------------------------------------------------------------------
@dataclass
class Inventory:
    repo: Path
    sources: list[Source] = field(default_factory=list)
    imported: dict[str, str] = field(default_factory=dict)        # source key -> Workgang task id
    handed_off: dict[str, str] = field(default_factory=dict)      # prose path -> planning task id
    skip_prose: str = ""                                          # why prose isn't handed off, or ""

    def new_tasks(self, s: Source) -> list[MTask]:
        return [t for t in s.open_tasks if t.key not in self.imported]

    def new_paths(self, s: Source) -> list[str]:
        return [p for p in s.paths if p not in self.handed_off] if s.fuzzy else []

    def to_dict(self) -> dict[str, Any]:
        return {"repo": str(self.repo), "imported": len(self.imported), "skip_prose": self.skip_prose,
                "sources": [{**s.to_dict(), "new": len(self.new_tasks(s)), "new_paths": self.new_paths(s)}
                            for s in self.sources]}


def load_manifest(repo: Path) -> dict[str, Any]:
    p = specs.workgang_dir(repo) / MANIFEST
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    return {"items": dict(data.get("items") or {}), "prose": dict(data.get("prose") or {})}


def inventory(repo: Path | str, only: list[str] | None = None, github: bool = False,
              gh_run: Callable[[list[str]], str] | None = None) -> Inventory:
    """Detect and parse every known format in ``repo``. ``only`` limits it to detector ids (see
    :data:`DETECTORS`, plus ``github``). Reads files only; changes nothing."""
    repo = Path(repo).resolve()
    wanted = set(only or [])
    sources: list[Source] = []
    for name, detect in DETECTORS:
        if wanted and name not in wanted:
            continue
        try:
            sources += detect(repo)
        except Exception as e:  # noqa: BLE001 - one odd file must not stop the rest
            sources.append(Source(name, name, [], note=f"detector failed: {e}"))
    if github or "github" in wanted:
        try:
            sources += github_issues(repo, gh_run)
        except Exception as e:  # noqa: BLE001
            sources.append(Source("github", "GitHub issues", [], note=f"could not list issues: {e}"))
    m = load_manifest(repo)
    return Inventory(repo, sources, m["items"], m["prose"])


# ---- is there an agent to plan the prose? -------------------------------------------------------
NO_CLAUDE = "--no-claude was given"


def agent_problem(config: Any) -> str | None:
    """Why the configured default agent can't run the prose planning task, or None when it probably can.
    Only checks what is knowable without starting a session: a subscription login is assumed to work."""
    from .. import auth
    from ..runner import default_backend_name
    name = default_backend_name(config)
    if name == "fake":
        return None
    prof = (config.get("agents") or {}).get(name) if name != "claude" else None
    if name != "claude" and not isinstance(prof, dict):
        return f"agents.default names '{name}', which has no [agents.{name}] profile"
    if isinstance(prof, dict) and str(prof.get("type") or "claude") == "cli":
        from ..runner.cli import profile
        cmd = list(profile(prof).get("command") or [])
        if not cmd or shutil.which(str(cmd[0])) is None:
            return f"the '{name}' agent's command `{cmd[0] if cmd else '?'}` isn't installed"
        return None
    if importlib.util.find_spec("claude_agent_sdk") is None:
        return "the Claude Agent SDK isn't installed"
    return auth.problem(config)


def prose_skip_reason(config: Any, no_claude: bool = False) -> str:
    """Why prose should be left alone this run ("" to hand it off): ``--no-claude``, or no usable agent."""
    if no_claude:
        return NO_CLAUDE
    problem = agent_problem(config)
    return f"no agent session can start ({problem})" if problem else ""


def _skip_note(inv: Inventory, paths: list[str]) -> str:
    return (f"{len(paths)} prose file(s) not handed off because {inv.skip_prose}: " +
            ", ".join(f"`{p}`" for p in paths[:8]) + (f" (+{len(paths) - 8} more)" if len(paths) > 8 else "") +
            ". Structured sources are imported as usual; run `workgang migrate --apply` again once Claude Code "
            "(or another agent) is set up to turn these into tasks.")


def render(inv: Inventory) -> str:
    """A human-readable report of what was found and what `--apply` would create."""
    if not inv.sources:
        return ("No existing plans or tasks found. Supported: " + ", ".join(n for n, _ in DETECTORS) +
                ", github (with --github-issues).")
    lines = []
    for s in inv.sources:
        where = ", ".join(s.paths[:4]) + (f" (+{len(s.paths) - 4} more)" if len(s.paths) > 4 else "")
        if s.fuzzy:
            new = inv.new_paths(s)
            lines.append(f"* {s.label} [{s.format}] {where}")
            done = f"; {len(s.paths) - len(new)} already handed off" if len(new) < len(s.paths) else ""
            if inv.skip_prose and new:
                lines.append(f"    {len(new)} file(s) skipped: {inv.skip_prose}{done}")
            else:
                lines.append(f"    {len(new)} file(s) for a Claude Code planning task{done}")
        else:
            new = inv.new_tasks(s)
            lines.append(f"* {s.label} [{s.format}] {where}")
            if s.plans:
                lines.append(f"    {len(s.plans)} plan(s): {len(new)} new task(s), "
                             f"{len(s.open_tasks) - len(new)} already imported, {len(s.done_tasks)} done in source")
                for p in s.plans:
                    todo = [t for t in p.tasks if not t.done and t.key not in inv.imported]
                    if todo:
                        lines.append(f"    - {p.title}: " + "; ".join(t.title[:60] for t in todo[:5]) +
                                     (f"; ... (+{len(todo) - 5})" if len(todo) > 5 else ""))
        if s.note:
            lines.append(f"    note: {s.note}")
    return "\n".join(lines)


# ---- apply ---------------------------------------------------------------------------------------
def serving(repo: Path) -> bool:
    """True when a `workgang serve` for this repo answers. --apply commits on main and must not race
    the server's merges, so it refuses while one runs."""
    if not (specs.workgang_dir(repo) / "config.toml").is_file():
        return False
    from ..mcp_server import Http, server_url
    return Http(*server_url(repo)).alive()


SERVING_ERROR = ("`workgang serve` is running for this repository. Stop it, run the migration, then start it "
                 "again: migrating commits on main, which must not race the server's merges.")


PLANNER_BRIEF = """Migrate existing planning notes into Workgang tasks.

Read these files from the repository:

{files}

Propose tasks (propose_tasks) for the work they describe that is **not finished yet**. Skip anything the
notes, the code or the git history show as done. Merge duplicates, and size each task for one session
(under ~2 hours). Keep each task's description self-contained: say what to do, the acceptance criteria and
which source file and section it came from. Ask the user (ask_user) only where the notes conflict or a
priority is unclear.

{imported}Do not edit, move or delete the source files: migration is additive.
"""


@dataclass
class Applied:
    goal: str = ""
    plans: list[str] = field(default_factory=list)
    tasks: list[str] = field(default_factory=list)
    planners: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def _ordered(tasks: list[MTask]) -> tuple[list[MTask], set[tuple[str, str]]]:
    """Dependencies first. Edges that would close a cycle are returned so they can be dropped."""
    keys = {t.key for t in tasks}
    done: set[str] = set()
    out: list[MTask] = []
    cut: set[tuple[str, str]] = set()
    rest = list(tasks)
    while rest:
        nxt = next((t for t in rest if all(d in done or d not in keys for d in t.depends_on)), None)
        if nxt is None:
            nxt = rest[0]
            cut |= {(nxt.key, d) for d in nxt.depends_on if d in keys and d not in done}
        rest.remove(nxt)
        done.add(nxt.key)
        out.append(nxt)
    return out, cut


def apply(engine: Engine, inv: Inventory, goal_id: str | None = None) -> Applied:
    """Create Workgang plans and tasks for everything new in ``inv``, in one commit on main."""
    res = Applied()
    structured = [s for s in inv.sources if not s.fuzzy and inv.new_tasks(s)]
    prose = [s for s in inv.sources if s.fuzzy and inv.new_paths(s)]
    if inv.skip_prose and prose:
        res.notes.append(_skip_note(inv, [p for s in prose for p in inv.new_paths(s)]))
        prose = []
    if not structured and not prose:
        res.notes.insert(0, "nothing new to import")
        return res
    repo = engine.repo
    files: list[Path] = []
    if goal_id:
        if not any(g.id == goal_id for g in engine.store.goals()):
            raise ValueError(f"unknown goal {goal_id}")
    else:
        summary = "\n".join(f"- {s.label}: " + ", ".join(f"`{p}`" for p in s.paths[:6]) for s in structured + prose)
        g = Goal(engine.store.next_id("G"), GOAL_TITLE,
                 join("Work that already existed in this repository before it used Workgang, imported by "
                      "`workgang migrate`. The source files are unchanged.", summary))
        engine.store.upsert_goal(g)
        files.append(specs.write_goal(repo, g))
        goal_id = g.id
    res.goal = goal_id
    key_to_id = dict(inv.imported)
    done_keys = {t.key for s in inv.sources for t in s.done_tasks}
    for s in structured:
        for mp in s.plans:
            new = [t for t in mp.tasks if not t.done and t.key not in key_to_id]
            if not new:
                continue
            finished = [t for t in mp.tasks if t.done]
            done_list = ("Already done in the source (not imported):\n\n" +
                         "\n".join(f"- {t.title}" for t in finished[:40]) +
                         (f"\n- ... and {len(finished) - 40} more" if len(finished) > 40 else "")) if finished else ""
            p = Plan(engine.store.next_id("P"), goal_id, mp.title,
                     join(mp.body, done_list, f"Migrated from `{mp.ref}` ({s.label}) by `workgang migrate`."))
            engine.store.upsert_plan(p)
            files.append(specs.write_plan(repo, p))
            res.plans.append(p.id)
            ordered, cut = _ordered(new)
            for t in ordered:
                deps, unknown = [], []
                for d in t.depends_on:
                    if (t.key, d) in cut:
                        unknown.append(f"{d} (cycle)")
                    elif d in key_to_id:
                        if key_to_id[d] not in deps and engine.store.task(key_to_id[d]) is not None:
                            deps.append(key_to_id[d])
                    elif d not in done_keys:
                        unknown.append(d)
                try:
                    kind = Kind(t.kind)
                except ValueError:
                    kind = Kind.BUILD
                if kind == Kind.PLAN:
                    kind = Kind.BUILD
                body = join(t.body, f"_Migrated from `{t.ref}`._" if t.ref else "",
                            ("Dependencies in the source that could not be matched: " + ", ".join(unknown))
                            if unknown else "")
                task = engine._new_task(p.id, t.title[:200], kind, body, deps, priority=t.priority)
                files.append(specs.write_task(repo, task))
                key_to_id[t.key] = task.id
                res.tasks.append(task.id)
    handed = dict(inv.handed_off)
    imported_ids = [i for i in res.tasks] + [v for v in inv.imported.values()]
    for s in prose:
        paths = inv.new_paths(s)
        p = Plan(engine.store.next_id("P"), goal_id, f"Migrate: {s.label}",
                 "Tasks for unfinished work described in:\n\n" + "\n".join(f"- `{x}`" for x in paths))
        engine.store.upsert_plan(p)
        files.append(specs.write_plan(repo, p))
        res.plans.append(p.id)
        existing = [engine.store.task(i) for i in imported_ids[:80]]
        listing = "\n".join(f"- {t.id}: {t.title}" for t in existing if t)
        imported = (f"These tasks were already imported from structured sources; don't duplicate them, and use "
                    f"their ids in depends_on where your tasks build on them:\n\n{listing}\n\n") if listing else ""
        planner = engine._new_task(p.id, f"Plan: migrate {s.label.lower()}", Kind.PLAN,
                                   PLANNER_BRIEF.format(files="\n".join(f"- `{x}`" for x in paths),
                                                        imported=imported))
        files.append(specs.write_task(repo, planner))
        res.planners.append(planner.id)
        for x in paths:
            handed[x] = planner.id
    manifest = specs.workgang_dir(repo) / MANIFEST
    manifest.write_text(json.dumps({"version": 1, "items": key_to_id, "prose": handed}, indent=2, sort_keys=True)
                        + "\n", encoding="utf-8", newline="\n")
    files.append(manifest)
    engine._commit_main(files, f"workgang: migrate existing work ({len(res.tasks)} tasks, "
                               f"{len(res.planners)} planning tasks)")
    engine.poke()
    return res
