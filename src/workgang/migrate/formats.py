"""Detectors and parsers for the ways repositories already keep plans and tasks.

Each detector looks for one format with cheap file-system checks and parses what it finds into
:class:`~workgang.migrate.Source` objects. Structured formats (Task Master, Backlog.md, spec-kit,
Kiro, superpowers plans, Matt Pocock's ``.scratch`` tracker, CCPM, BMAD stories, checklists) become
plans and tasks directly. Prose (roadmaps, PRDs, free-form plans) is marked ``fuzzy`` and is handed to
a Workgang planning task, so Claude Code reads only the files that need judgement.

Parsing is deliberately forgiving: a malformed file becomes a note on its source, never an exception.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from .model import MPlan, MTask, Source

MAX_BYTES = 2_000_000
CHECK = re.compile(r"^(\s*)[-*+]\s+\[([ xX~/\-])\]\s+(.*\S)\s*$")
HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
FM = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.S)
DONE_WORDS = {"done", "complete", "completed", "closed", "resolved", "cancelled", "canceled", "wontfix",
              "won't fix", "wont-fix", "merged", "archived", "obsolete", "duplicate", "shipped", "finished"}
PRIORITIES = {"critical": 3, "urgent": 3, "highest": 3, "p0": 3, "high": 2, "p1": 2, "medium": 1, "normal": 1,
              "p2": 1, "low": 0, "p3": 0, "lowest": 0}


# ---- helpers -------------------------------------------------------------------------------------
def read(p: Path) -> str:
    try:
        if not p.is_file() or p.stat().st_size > MAX_BYTES:
            return ""
        return p.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    except OSError:
        return ""


def rel(repo: Path, p: Path) -> str:
    try:
        return p.relative_to(repo).as_posix()
    except ValueError:
        return p.as_posix()


def front_matter(text: str) -> tuple[dict[str, Any], str]:
    m = FM.match(text)
    if not m:
        return {}, text
    try:
        meta = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return {}, text
    return (meta if isinstance(meta, dict) else {}), m.group(2)


def is_done(status: Any) -> bool:
    s = str(status or "").strip().lower().replace("_", " ")
    return s in DONE_WORDS or s.replace(" ", "-") in DONE_WORDS


def priority(value: Any) -> int:
    if isinstance(value, int):
        return value
    return PRIORITIES.get(str(value or "").strip().lower(), 0)


def as_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [s.strip() for s in re.split(r"[,\s]+", str(value)) if s.strip()]


def first_heading(text: str) -> str:
    for line in text.splitlines():
        if m := HEADING.match(line):
            return m.group(2).strip()
    return ""


def checked(mark: str) -> bool:
    return mark in "xX"


def section_done(lines: list[str]) -> bool | None:
    """True if every checkbox in lines is ticked, False if any is open, None if there are none."""
    marks = [m.group(2) for ln in lines if (m := CHECK.match(ln))]
    if not marks:
        return None
    return all(checked(x) for x in marks)


def humanise(stem: str) -> str:
    s = re.sub(r"^\d+[-_. ]+", "", stem)
    s = re.sub(r"[-_]+", " ", s).strip()
    return (s[:1].upper() + s[1:]) if s else stem


def chain(tasks: list[MTask]) -> None:
    """Make each task depend on the one before it (for formats that are worked top to bottom)."""
    for prev, t in zip(tasks, tasks[1:], strict=False):
        if prev.key not in t.depends_on:
            t.depends_on.append(prev.key)


def refs_section(repo: Path, folder: Path, names: tuple[str, ...]) -> str:
    found = [rel(repo, folder / n) for n in names if (folder / n).is_file()]
    if not found:
        return ""
    return "Source documents (read them for detail):\n\n" + "\n".join(f"- `{f}`" for f in found)


def join(*parts: str) -> str:
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


# ---- Task Master ---------------------------------------------------------------------------------
def task_master(repo: Path) -> list[Source]:
    """claude-task-master: ``.taskmaster/tasks/tasks.json`` (tagged or legacy), or ``tasks/tasks.json``."""
    out = []
    for path in (repo / ".taskmaster" / "tasks" / "tasks.json", repo / "tasks" / "tasks.json"):
        text = read(path)
        if not text:
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            out.append(Source("task-master", "Task Master", [rel(repo, path)], note=f"could not parse: {e}"))
            continue
        if isinstance(data, dict) and isinstance(data.get("tasks"), list):
            tags = {"master": data}
        elif isinstance(data, dict):
            tags = {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("tasks"), list)}
        else:
            tags = {}
        if not tags:
            continue
        src = Source("task-master", "Task Master", [rel(repo, path)])
        for tag, body in tags.items():
            plan = MPlan(f"task-master:{tag}", f"Task Master: {tag}" if len(tags) > 1 or tag != "master"
                         else "Task Master tasks", ref=rel(repo, path))
            for raw in body["tasks"]:
                if not isinstance(raw, dict) or "id" not in raw:
                    continue
                tid = str(raw["id"])
                subs = raw.get("subtasks") or []
                sub_lines = []
                for s in subs if isinstance(subs, list) else []:
                    if isinstance(s, dict):
                        mark = "x" if is_done(s.get("status")) else " "
                        detail = str(s.get("description") or "").strip()
                        sub_lines.append(f"- [{mark}] {s.get('title', s.get('id'))}" + (f": {detail}" if detail else ""))
                body_text = join(str(raw.get("description") or ""),
                                 f"## Details\n\n{raw['details']}" if raw.get("details") else "",
                                 f"## Test strategy\n\n{raw['testStrategy']}" if raw.get("testStrategy") else "",
                                 "## Subtasks\n\n" + "\n".join(sub_lines) if sub_lines else "")
                deps = [f"task-master:{tag}:{str(d).split('.')[0]}" for d in raw.get("dependencies") or []]
                status = str(raw.get("status") or "")
                plan.tasks.append(MTask(f"task-master:{tag}:{tid}", str(raw.get("title") or f"Task {tid}"),
                                        body_text, deps, priority=priority(raw.get("priority")) - (
                                            1 if status == "deferred" else 0),
                                        done=is_done(status), ref=f"{rel(repo, path)}#{tag}/{tid}"))
            src.plans.append(plan)
        out.append(src)
        break   # the .taskmaster file wins over a legacy copy
    return out


# ---- Backlog.md ----------------------------------------------------------------------------------
_HTML_COMMENT = re.compile(r"<!--.*?-->\n?", re.S)


def backlog_md(repo: Path) -> list[Source]:
    """Backlog.md: ``backlog/tasks/*.md`` with YAML front matter (status, dependencies, priority)."""
    roots = []
    cfg = read(repo / "backlog.config.yml") or read(repo / "backlog" / "config.yml")
    if cfg:
        try:
            custom = (yaml.safe_load(cfg) or {}).get("backlog_directory")
        except (yaml.YAMLError, AttributeError):
            custom = None
        if custom:
            roots.append(repo / str(custom))
    roots += [repo / "backlog", repo / ".backlog"]
    for root in roots:
        tasks_dir = root / "tasks"
        files = sorted(tasks_dir.glob("*.md")) if tasks_dir.is_dir() else []
        if not files:
            continue
        src = Source("backlog-md", "Backlog.md", [rel(repo, tasks_dir)])
        drafts = list((root / "drafts").glob("*.md")) if (root / "drafts").is_dir() else []
        if drafts:
            src.note = f"{len(drafts)} draft(s) in {rel(repo, root / 'drafts')} left out; promote them first"
        plan = MPlan("backlog-md", "Backlog.md tasks", ref=rel(repo, tasks_dir))
        for f in files:
            meta, body = front_matter(read(f))
            tid = str(meta.get("id") or f.stem.split(" ")[0]).strip().lower()
            body = _HTML_COMMENT.sub("", body).strip()
            parent = meta.get("parent_task_id") or meta.get("parent")
            if parent:
                body = join(body, f"Part of {parent}.")
            if meta.get("labels"):
                body = join(body, "Labels: " + ", ".join(as_list(meta.get("labels"))))
            plan.tasks.append(MTask(f"backlog-md:{tid}", str(meta.get("title") or humanise(f.stem)), body,
                                    [f"backlog-md:{d.lower()}" for d in as_list(meta.get("dependencies"))],
                                    priority=priority(meta.get("priority")), done=is_done(meta.get("status")),
                                    ref=rel(repo, f)))
        src.plans.append(plan)
        return [src]
    return []


# ---- CCPM ----------------------------------------------------------------------------------------
def ccpm(repo: Path) -> list[Source]:
    """Claude Code PM: ``.claude/epics/<epic>/epic.md`` plus numbered task files."""
    epics = repo / ".claude" / "epics"
    if not epics.is_dir():
        return []
    src = Source("ccpm", "CCPM epics", [rel(repo, epics)])
    for epic_md in sorted(epics.glob("*/epic.md")):
        folder = epic_md.parent
        if folder.name.startswith(".") or folder.name in ("archived", ".archived"):
            continue
        meta, body = front_matter(read(epic_md))
        name = folder.name
        plan = MPlan(f"ccpm:{name}", f"Epic: {meta.get('name') or humanise(name)}",
                     body=join(body.strip()[:4000], f"Epic file: `{rel(repo, epic_md)}`"), ref=rel(repo, epic_md))
        for f in sorted(folder.glob("*.md"), key=lambda p: (len(p.stem), p.stem)):
            if not re.fullmatch(r"\d+", f.stem):
                continue
            tmeta, tbody = front_matter(read(f))
            title = str(tmeta.get("name") or tmeta.get("title") or first_heading(tbody) or f"Task {f.stem}")
            notes = []
            if tmeta.get("conflicts_with"):
                notes.append("Conflicts with: " + ", ".join(as_list(tmeta.get("conflicts_with"))))
            if tmeta.get("github"):
                notes.append(f"GitHub: {tmeta['github']}")
            plan.tasks.append(MTask(f"ccpm:{name}:{int(f.stem)}", title, join(tbody, *notes),
                                    [f"ccpm:{name}:{int(d)}" for d in as_list(tmeta.get("depends_on"))
                                     if str(d).isdigit()],
                                    done=is_done(tmeta.get("status")), ref=rel(repo, f)))
        src.plans.append(plan)
    return [src] if src.plans else []


# ---- spec-kit ------------------------------------------------------------------------------------
_PHASE = re.compile(r"^##\s+(Phase\s+[\w.]+\s*[:\-–]?\s*.*\S)\s*$", re.I)


def spec_kit(repo: Path) -> list[Source]:
    """GitHub spec-kit: ``specs/<NNN-feature>/tasks.md``. One Workgang task per phase.

    spec-kit tasks are a few minutes each, so each phase becomes one task carrying its checklist.
    Setup and foundational phases block what follows; user-story phases run in parallel; a later
    non-story phase (polish) waits for the stories before it."""
    files = sorted((repo / "specs").glob("*/tasks.md")) if (repo / "specs").is_dir() else []
    if not files:
        return []
    src = Source("spec-kit", "spec-kit", [rel(repo, repo / "specs")])
    for f in files:
        folder = f.parent
        text = read(f)
        phases: list[tuple[str, list[str]]] = []
        for line in text.splitlines():
            if m := _PHASE.match(line):
                phases.append((m.group(1).strip(), []))
            elif phases:
                phases[-1][1].append(line)
        if not phases:   # no phase headings: one task for the whole file
            phases = [(f"Implement {humanise(folder.name)}", text.splitlines())]
        plan = MPlan(f"spec-kit:{folder.name}", f"Spec: {humanise(folder.name)}",
                     body=refs_section(repo, folder, ("spec.md", "plan.md", "research.md", "data-model.md",
                                                      "quickstart.md", "tasks.md")), ref=rel(repo, f))
        barrier: list[str] = []
        stories: list[str] = []
        for i, (title, lines) in enumerate(phases, 1):
            key = f"spec-kit:{folder.name}:{i}"
            items = [ln for ln in lines if CHECK.match(ln)]
            body = "\n".join(lines).strip()
            if not items and not body:
                continue
            is_story = bool(re.search(r"user\s+story|\bUS\d+\b", title, re.I))
            deps = list(barrier) if is_story else (stories or list(barrier))
            if is_story:
                stories.append(key)
            else:
                barrier, stories = [key], []
            title = re.sub(r"^Phase\s+[\w.]+\s*[:\-–]?\s*", "", title, flags=re.I) or title
            plan.tasks.append(MTask(key, title, join(body, f"From `{rel(repo, f)}` (spec-kit). Tick the items "
                                                           "there as you finish them."),
                                    deps, done=bool(section_done(lines)), ref=rel(repo, f)))
        src.plans.append(plan)
    return [src]


# ---- Kiro ----------------------------------------------------------------------------------------
def kiro(repo: Path) -> list[Source]:
    """Kiro specs: ``.kiro/specs/<feature>/tasks.md``; top-level checkboxes are tasks, worked in order."""
    root = repo / ".kiro" / "specs"
    files = sorted(root.glob("*/tasks.md")) if root.is_dir() else []
    if not files:
        return []
    src = Source("kiro", "Kiro specs", [rel(repo, root)])
    for f in files:
        folder = f.parent
        plan = MPlan(f"kiro:{folder.name}", f"Spec: {humanise(folder.name)}",
                     body=refs_section(repo, folder, ("requirements.md", "design.md", "tasks.md")), ref=rel(repo, f))
        items: list[tuple[MTask, list[str]]] = []
        for n, line in enumerate(read(f).splitlines(), 1):
            m = CHECK.match(line)
            if m and not m.group(1):
                title = re.sub(r"^\d+(\.\d+)*\.?\s+", "", m.group(3)).strip()
                items.append((MTask(f"kiro:{folder.name}:{n}", title, done=checked(m.group(2)),
                                    ref=f"{rel(repo, f)}:{n}"), []))
            elif items:
                items[-1][1].append(line)
        for task, lines in items:
            task.body = join("\n".join(lines), f"From `{rel(repo, f)}` (Kiro).")
            if section_done(lines) is False:
                task.done = False
            plan.tasks.append(task)
        chain(plan.tasks)
        if plan.tasks:
            src.plans.append(plan)
    return [src] if src.plans else []


# ---- superpowers ---------------------------------------------------------------------------------
_SP_TASK = re.compile(r"^###\s+Task\s+(\d+)\s*[:.\-–]?\s*(.*\S)?\s*$", re.I)


def superpowers(repo: Path) -> list[Source]:
    """obra/superpowers implementation plans: ``docs/superpowers/plans/*.md`` (older: ``docs/plans``).

    ``### Task N: Name`` sections become tasks in order; a plan without them is left to Claude."""
    out = []
    structured = Source("superpowers", "superpowers plans", [])
    fuzzy = Source("superpowers-prose", "superpowers plans without task sections", [], fuzzy=True)
    for folder in (repo / "docs" / "superpowers" / "plans", repo / "docs" / "plans"):
        if not folder.is_dir():
            continue
        for f in sorted(folder.glob("*.md")):
            text = read(f)
            title = first_heading(text) or humanise(f.stem)
            sections: list[tuple[str, list[str]]] = []
            preamble: list[str] = []
            for line in text.splitlines():
                if m := _SP_TASK.match(line):
                    sections.append((m.group(2) or f"Task {m.group(1)}", []))
                elif sections:
                    sections[-1][1].append(line)
                else:
                    preamble.append(line)
            if not sections:
                if section_done(text.splitlines()) is not True:
                    fuzzy.paths.append(rel(repo, f))
                continue
            goal = next((ln for ln in preamble if ln.startswith("**Goal")), "")
            plan = MPlan(f"superpowers:{f.stem}", re.sub(r"\s+Implementation Plan$", "", title),
                         body=join(goal, f"Plan file: `{rel(repo, f)}`. Each task below is one `### Task` section "
                                         "of it; tick its steps there as you go."), ref=rel(repo, f))
            for i, (name, lines) in enumerate(sections, 1):
                body = "\n".join(lines).strip()
                body = re.sub(r"\n-{3,}\s*$", "", body)
                plan.tasks.append(MTask(f"superpowers:{f.stem}:{i}", name, body,
                                        done=section_done(lines) is True, ref=rel(repo, f)))
            chain(plan.tasks)
            structured.plans.append(plan)
            if rel(repo, folder) not in structured.paths:
                structured.paths.append(rel(repo, folder))
    if structured.plans:
        out.append(structured)
    if fuzzy.paths:
        out.append(fuzzy)
    return out


# ---- Matt Pocock's skills: local issue tracker ----------------------------------------------------
_FIELD = re.compile(r"^\**(Status|Type|Blocked by|Labels?)\**\s*:\s*\**\s*(.*?)\s*$", re.I | re.M)
SCRATCH_KINDS = {"grilling": "grill", "grill": "grill", "research": "review", "prototype": "build", "task": "build"}
SCRATCH_STATUS_KINDS = {"ready-for-human": "external", "needs-info": "grill"}


def scratch(repo: Path) -> list[Source]:
    """mattpocock/skills with the local-files tracker: ``.scratch/<feature>/issues/NN-slug.md``.

    Reads the ``Status:``, ``Type:`` and ``Blocked by: NN, NN`` lines. Features with only a spec or a
    wayfinder map are left to Claude."""
    root = repo / ".scratch"
    if not root.is_dir():
        return []
    src = Source("scratch", "Matt Pocock skills (.scratch issues)", [rel(repo, root)])
    fuzzy = Source("scratch-specs", "Matt Pocock skills specs without issues", [], fuzzy=True)
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        issues = sorted((folder / "issues").glob("*.md")) if (folder / "issues").is_dir() else []
        if not issues:
            for name in ("spec.md", "map.md", "prd.md", "PRD.md"):
                if (folder / name).is_file():
                    fuzzy.paths.append(rel(repo, folder / name))
            continue
        plan = MPlan(f"scratch:{folder.name}", humanise(folder.name),
                     body=refs_section(repo, folder, ("spec.md", "map.md", "prd.md")), ref=rel(repo, folder))
        for f in issues:
            text = read(f)
            meta, body = front_matter(text)
            fields = {k.lower().rstrip("s") if k.lower().startswith("label") else k.lower(): v
                      for k, v in _FIELD.findall(body.split("## Comments")[0])}
            fields.update({str(k).lower(): str(v) for k, v in meta.items()})
            status = fields.get("status", "").strip().lower()
            num = re.match(r"(\d+)", f.stem)
            key = f"scratch:{folder.name}:{int(num.group(1)) if num else f.stem}"
            kind = SCRATCH_STATUS_KINDS.get(status) or SCRATCH_KINDS.get(fields.get("type", "").strip().lower(),
                                                                         "build")
            deps = [f"scratch:{folder.name}:{int(d)}" for d in re.findall(r"\d+", fields.get("blocked by", ""))]
            plan.tasks.append(MTask(key, first_heading(body) or humanise(f.stem), body.strip(), deps, kind=kind,
                                    done=is_done(status) or status in ("wontfix",), ref=rel(repo, f)))
        src.plans.append(plan)
    out = [src] if src.plans else []
    if tracker := read(repo / "docs" / "agents" / "issue-tracker.md"):
        if re.search(r"\bgithub\b", tracker, re.I) and not src.plans:
            note = Source("scratch-github", "Matt Pocock skills (GitHub tracker)", [rel(repo, repo / "docs/agents")],
                          note="docs/agents/issue-tracker.md points at GitHub issues; run with --github-issues")
            out.append(note)
    if fuzzy.paths:
        out.append(fuzzy)
    return out


# ---- BMAD stories --------------------------------------------------------------------------------
def bmad(repo: Path) -> list[Source]:
    """BMAD Method: story files in ``docs/stories/`` with a ``## Status`` section; worked in order per epic."""
    folder = repo / "docs" / "stories"
    files = sorted(folder.glob("*.md")) if folder.is_dir() else []
    if not files:
        return []
    plans: dict[str, MPlan] = {}
    for f in files:
        text = read(f)
        m = re.search(r"^##\s+Status\s*\n+\s*(.+)$", text, re.M | re.I)
        status = (m.group(1) if m else "").strip().strip("*_").lower()
        title = first_heading(text) or humanise(f.stem)
        epic = (re.match(r"(\d+)\.", f.stem) or re.search(r"Story\s+(\d+)\.", title) or [None, "stories"])[1]
        plan = plans.setdefault(epic, MPlan(f"bmad:{epic}", f"BMAD epic {epic}" if epic != "stories" else
                                            "BMAD stories", body=refs_section(repo, repo / "docs",
                                                                              ("prd.md", "architecture.md")),
                                            ref=rel(repo, folder)))
        plan.tasks.append(MTask(f"bmad:{f.stem}", re.sub(r"^Story\s+[\d.]+\s*:\s*", "", title), text.strip(),
                                done=is_done(status), ref=rel(repo, f)))
    for p in plans.values():
        chain(p.tasks)
    return [Source("bmad", "BMAD stories", [rel(repo, folder)], plans=list(plans.values()))]


# ---- Claude Code plan files ----------------------------------------------------------------------
def claude_plans(repo: Path) -> list[Source]:
    """``.claude/plans/*.md``: plan files with a ``todos`` list in front matter are parsed; prose
    plans (Claude Code's plan mode) go to Claude."""
    folder = repo / ".claude" / "plans"
    files = sorted(folder.glob("*.md")) if folder.is_dir() else []
    if not files:
        return []
    src = Source("claude-plans", "Claude Code plan files", [rel(repo, folder)])
    fuzzy = Source("claude-plans-prose", "Claude Code plan-mode plans", [], fuzzy=True)
    for f in files:
        meta, body = front_matter(read(f))
        todos = meta.get("todos")
        if not isinstance(todos, list) or not todos:
            fuzzy.paths.append(rel(repo, f))
            continue
        stem = f.name.removesuffix(".plan.md").removesuffix(".md")
        plan = MPlan(f"claude-plans:{stem}", str(meta.get("name") or meta.get("title") or humanise(stem)),
                     body=join(body.strip()[:4000], f"Plan file: `{rel(repo, f)}`"), ref=rel(repo, f))
        for i, td in enumerate(todos, 1):
            if not isinstance(td, dict):
                td = {"content": str(td)}
            tid = str(td.get("id") or i)
            plan.tasks.append(MTask(f"claude-plans:{stem}:{tid}", str(td.get("content") or td.get("title") or tid),
                                    str(td.get("description") or ""),
                                    [f"claude-plans:{stem}:{d}" for d in as_list(td.get("dependencies"))],
                                    done=is_done(td.get("status")), ref=rel(repo, f)))
        src.plans.append(plan)
    return [s for s in (src if src.plans else None, fuzzy if fuzzy.paths else None) if s]


def file_id(f: Path) -> tuple[int, int] | str:
    """Identity of a file that also holds on case-insensitive file systems (macOS, Windows), where
    ``TODO.md`` and ``todo.md`` are one file and ``Path.resolve()`` keeps the spelling it was given."""
    try:
        st = f.stat()
    except OSError:
        return str(f.resolve())
    return (st.st_dev, st.st_ino) if st.st_ino else str(f.resolve()).casefold()


# ---- checklists: TODO.md and friends -------------------------------------------------------------
CHECKLIST_FILES = ("TODO.md", "TODO", "todo.md", "TASKS.md", "tasks.md", "tasks/todo.md", "BACKLOG.md",
                   "docs/TODO.md", "docs/tasks.md")
_DONE_HEADING = re.compile(r"\b(done|completed?|finished|shipped|archive[d]?)\b", re.I)


def checklists(repo: Path) -> list[Source]:
    """Markdown checklists (``- [ ] item``) in TODO-style files. Headings group items into plans;
    ticked items and items under a "Done" heading are skipped. A TODO.md made of ``##`` sections
    without checkboxes (one prompt per section) becomes one task per section."""
    out = []
    seen: set[object] = set()
    for name in CHECKLIST_FILES:
        f = repo / name
        if not f.is_file() or file_id(f) in seen:
            continue
        seen.add(file_id(f))
        text = read(f)
        r = rel(repo, f)
        src = Source("checklist", f"Checklist in {r}", [r])
        group_title = humanise(f.stem) if f.stem.lower() != "todo" else "To do"
        plans: list[MPlan] = []
        cur_plan: MPlan | None = None
        cur: MTask | None = None
        in_done = False
        sections: list[tuple[str, list[str]]] = []
        for n, line in enumerate(text.splitlines(), 1):
            h = HEADING.match(line)
            if h and len(h.group(1)) <= 3:
                if len(h.group(1)) >= 2:
                    sections.append((h.group(2), []))
                in_done = bool(_DONE_HEADING.search(h.group(2)))
                if len(h.group(1)) >= 2 or not plans:
                    cur_plan = MPlan(f"checklist:{r}:{n}", h.group(2) if len(h.group(1)) >= 2 else group_title,
                                     ref=f"{r}:{n}")
                    plans.append(cur_plan)
                cur = None
                continue
            if sections:
                sections[-1][1].append(line)
            m = CHECK.match(line)
            if m and len(m.group(1).expandtabs(4)) < 2:
                if cur_plan is None:
                    cur_plan = MPlan(f"checklist:{r}", group_title, ref=r)
                    plans.append(cur_plan)
                cur = MTask(f"checklist:{r}:{n}", m.group(3), done=checked(m.group(2)) or in_done, ref=f"{r}:{n}")
                cur_plan.tasks.append(cur)
            elif cur is not None and line.strip() and line[:1].isspace():
                cur.body = (cur.body + "\n" + line.strip()).strip()
            elif cur is not None and line.strip():
                cur = None
        src.plans = [p for p in plans if p.tasks]
        if not src.plans and sections and not CHECK.search(text):
            plan = MPlan(f"checklist:{r}", group_title, ref=r)
            for i, (title, lines) in enumerate(sections, 1):
                if _DONE_HEADING.search(title):
                    continue
                plan.tasks.append(MTask(f"checklist:{r}:s{i}", title, "\n".join(lines).strip(), ref=r))
            src.plans = [plan] if plan.tasks else []
        if src.plans:
            out.append(src)
        elif text.strip():
            out.append(Source("notes", f"Notes in {r}", [r], fuzzy=True))
    return out


# ---- prose: roadmaps, PRDs, plans ----------------------------------------------------------------
PROSE_FILES = ("ROADMAP.md", "docs/ROADMAP.md", "docs/roadmap.md", "PLAN.md", "docs/PLAN.md", "docs/plan.md",
               "PRD.md", "prd.md", "docs/prd.md", "docs/PRD.md", "SPEC.md", "docs/SPEC.md", "docs/spec.md",
               "IDEAS.md", "NEXT.md")


def prose(repo: Path) -> list[Source]:
    """Free-form planning documents that need judgement: Claude reads them in a planning task."""
    paths = []
    seen: set[object] = set()
    for name in PROSE_FILES:
        f = repo / name
        if f.is_file() and file_id(f) not in seen and read(f).strip():
            seen.add(file_id(f))
            paths.append(rel(repo, f))
    prds = repo / ".claude" / "prds"
    if prds.is_dir():
        epics = repo / ".claude" / "epics"
        for f in sorted(prds.glob("*.md")):
            if not (epics / f.stem).is_dir():   # PRDs already split into an epic are covered by ccpm
                paths.append(rel(repo, f))
    return [Source("prose", "Roadmaps, plans and PRDs", paths, fuzzy=True)] if paths else []


DETECTORS: list[tuple[str, Callable[[Path], list[Source]]]] = [
    ("task-master", task_master),
    ("backlog-md", backlog_md),
    ("spec-kit", spec_kit),
    ("kiro", kiro),
    ("superpowers", superpowers),
    ("scratch", scratch),
    ("ccpm", ccpm),
    ("bmad", bmad),
    ("claude-plans", claude_plans),
    ("checklist", checklists),
    ("prose", prose),
]
