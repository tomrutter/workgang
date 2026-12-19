"""Global context management and prompt assembly for sessions."""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from .models import Kind, Task
from .store import Store

GLOBAL_TEMPLATE = """# Project context

Describe the project here: what it is, who it is for, conventions, constraints.
Every Workgang session reads this file, so keep it short and current.
"""

DECISIONS_TEMPLATE = """# Decision log

Append-only. Workgang adds answers to grilling questions and approved reviews here. Each session is
briefed with the entries from its own plan and from the tasks it depends on (newest first, within a
budget). Decisions that apply everywhere belong in standing.md.
"""

STANDING_TEMPLATE = """# Standing decisions

Decisions every session must follow, whatever plan it belongs to: language and framework choices,
coding conventions, things never to do. Keep this short; it goes into every briefing.
"""

CLAUDE_POINTER = ("Project context lives in `.workgang/context/` (global.md, standing.md, decisions.md). "
                  "Sessions started by Workgang already have the relevant parts in their briefing and "
                  "shouldn't re-read these files; in a session you started yourself, read them first.")
OLD_POINTERS = ["See `.workgang/context/global.md` and `.workgang/context/decisions.md` for project context and decisions."]

HANDOFF_REQUEST = """Workgang is moving this task to a fresh session to keep context small. Write a handoff for
the next session, who has the original briefing but none of this conversation. Cover: what is done
(files, commits), what is in progress, what remains, decisions and answers from the user, dead
ends to avoid, and the exact next step. Be specific and brief (under 400 words). Don't call any tools."""

RULES = """
## You are running inside Workgang

Workgang is an orchestrator that runs many Claude Code sessions over a DAG of tasks. You are working
on exactly one task, in your own git worktree on branch `workgang/<task-id>`. Other sessions work in
parallel on other tasks; Workgang merges finished work into main.

Use the `mcp__workgang__*` tools to talk to Workgang:
- `ask_user` when you need a decision or information from the user. Batch your questions, give
  options where sensible, then END YOUR TURN. Their answers arrive as your next message.
- `request_review` once you've written a markdown document the user should approve. Then end your
  turn. Their verdict and comments arrive as your next message.
- `propose_tasks` (planning tasks only) to submit the task DAG for a plan.
- `complete_task` when the task is finished. Give a short outcome summary for the tasks that depend on
  yours: what was done, where things live, decisions made, and caveats.
- `report_blocked` if you cannot proceed for a reason the user must fix (missing access, broken
  environment, contradictory requirements).
- `share_note` to tell the sessions working in parallel (and later tasks) about an interface you
  created or changed, a warning, a convention, a decision or a discovery they would otherwise trip over.

Messages from the user or notes from other sessions may arrive while you work, attached to a tool
result. Read them and take them into account.

Rules:
- Stay inside your worktree. Don't touch main or other branches, and don't push.
- Commit your work with clear messages as you go. Workgang commits anything you leave uncommitted.
- Don't edit files under `.workgang/plans`, `.workgang/goals` or `.workgang/context`. Workgang owns them.
  Review documents go in `.workgang/reviews/<task-id>.md`.
- If a tool call is refused, a permission request has gone to the user. End your turn; you'll be
  told when it's granted.
- Never finish without calling `complete_task`, `ask_user`, `request_review` or `report_blocked`.
"""

KIND_GUIDANCE = {
    Kind.BUILD: """Implement the task and meet its acceptance criteria. Add or update tests; the merge
gate runs the project's checks after rebasing onto main. Run the tests yourself before you call
complete_task.""",
    Kind.PLAN: """Break the goal or plan into a DAG of small tasks (ideally each under ~2 hours of work).
Each task needs a kind: build, grill (interview the user), review (a doc for the user to approve) or
external (waiting on outside data). Give each one acceptance criteria and its dependencies, and give each
build task at least one `acceptance` check of kind `command` (the command that proves it is done). Put
grill/review tasks early, where decisions unblock building. If the project has no tests, add an early
build task that sets up a test harness, because merges are gated on tests.
Give each build task a `scope`: glob patterns of the paths it may change (e.g. `packages/api/**`,
`docs/api/*.md`). Tasks whose scopes don't overlap run in parallel without merge conflicts, and the
merge gate rejects changes outside a task's scope, so in a monorepo keep each task to one package
where you can. Leave scope out only for genuinely cross-cutting tasks, and then give a `scope_reason`.
Give each external task an `owner` and a `done_when` (the signal that it is complete). Workgang lints the
proposal (missing acceptance criteria or scope, overlapping scopes of tasks that can run at the same time,
large estimates over 2); errors block approval, so fix them before you request the review.
Optionally give a task a `model` ('haiku' for small mechanical work, 'opus' for hard design or debugging)
and an `effort`; leave them out for the default.
Steps: 1) read the context and the code; 2) if crucial information is missing, ask_user first;
3) write `.workgang/reviews/<task-id>.md` explaining the plan, with a mermaid graph of the DAG;
4) call propose_tasks with the tasks; 5) call request_review. When it's approved, call
complete_task. When changes are requested, revise (propose_tasks again replaces the drafts).""",
    Kind.GRILL: """Interview the user to settle the open questions this task describes. Use ask_user with
focused, numbered questions, each with options where possible and your recommended option first.
Several rounds are fine. Finish with complete_task, whose summary lists the decisions as bullet
points (they go into the decision log).""",
    Kind.REVIEW: """Write the requested document to `.workgang/reviews/<task-id>.md` (markdown; mermaid
diagrams are fine), commit it, then call request_review. Revise on feedback. When it's approved,
call complete_task with a summary.""",
}


def ensure_context_files(repo: Path) -> list[Path]:
    ctx = repo / ".workgang" / "context"
    ctx.mkdir(parents=True, exist_ok=True)
    created = []
    for name, tmpl in (("global.md", GLOBAL_TEMPLATE), ("decisions.md", DECISIONS_TEMPLATE),
                       ("standing.md", STANDING_TEMPLATE)):
        p = ctx / name
        if not p.exists():
            p.write_text(tmpl, encoding="utf-8", newline="\n")
            created.append(p)
    return created


def append_decision(repo: Path, task: Task, text: str) -> Path:
    p = repo / ".workgang" / "context" / "decisions.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text(DECISIONS_TEMPLATE, encoding="utf-8", newline="\n")
    stamp = time.strftime("%Y-%m-%d")
    with p.open("a", encoding="utf-8", newline="\n") as f:
        f.write(f"\n## {stamp} · {task.id} · {task.title}\n\n{text.strip()}\n")
    return p


def append_standing(repo: Path, task: Task, text: str) -> Path:
    """Save the user's answer as standing guidance: every later session is briefed with standing.md."""
    p = repo / ".workgang" / "context" / "standing.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text(STANDING_TEMPLATE, encoding="utf-8", newline="\n")
    stamp = time.strftime("%Y-%m-%d")
    with p.open("a", encoding="utf-8", newline="\n") as f:
        f.write(f"\n## {stamp} · from {task.id} · {task.title}\n\n{text.strip()}\n")
    return p


def _read(p: Path, limit: int = 20_000) -> str:
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    if len(text) > limit:
        text = text[:limit] + f"\n\n[… truncated; the full file is {p.name}]"
    return text


_ENTRY = re.compile(r"^## (?P<date>\d{4}-\d{2}-\d{2}) · (?P<task>[^ ]+) · (?P<title>.*)$", re.M)


def decision_entries(repo: Path) -> list[dict[str, str]]:
    """Entries of decisions.md in file order (oldest first)."""
    try:
        text = (repo / ".workgang" / "context" / "decisions.md").read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    marks = list(_ENTRY.finditer(text))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append({"date": m.group("date"), "task_id": m.group("task"), "title": m.group("title").strip(),
                    "text": text[m.start():end].strip()})
    return out


def ancestors(store: Store, task: Task) -> set[str]:
    seen: set[str] = set()
    stack = list(task.depends_on)
    while stack:
        tid = stack.pop()
        if tid in seen:
            continue
        seen.add(tid)
        t = store.task(tid)
        if t:
            stack.extend(t.depends_on)
    return seen


def relevant_decisions(repo: Path, store: Store, task: Task, budget: int) -> tuple[str, int, int]:
    """Decision entries from the task's own plan and its ancestors, newest first within budget.

    Returns (markdown, included, omitted)."""
    plan_tasks = {t.id for t in store.tasks(task.plan_id)}
    wanted = plan_tasks | ancestors(store, task) | {task.id}
    entries = [e for e in decision_entries(repo) if e["task_id"] in wanted]
    kept: list[str] = []
    used = 0
    for e in reversed(entries):            # newest first
        if used + len(e["text"]) > budget and kept:
            break
        kept.append(e["text"][:budget])
        used += len(e["text"])
    omitted = len(entries) - len(kept)
    return "\n\n".join(reversed(kept)), len(kept), omitted


def build_prompt(repo: Path, store: Store, task: Task, config: Any = None,
                 handoff: str = "", now: str = "") -> str:
    """The first message of a task's session. With `handoff`, the briefing for a fresh session that
    continues the task from a previous session's handoff summary."""
    ctx = repo / ".workgang" / "context"
    budget = int(config.get("context.decisions_chars", 12000)) if config else 12000
    standing_budget = int(config.get("context.standing_chars", 8000)) if config else 8000
    plan = store.plan(task.plan_id)
    goal = next((g for g in store.goals() if plan and g.id == plan.goal_id), None)
    parts = [f"# Task {task.id}: {task.title}\n\nKind: **{task.kind}**\n"]
    if g := _read(ctx / "global.md").strip():
        parts.append(f"## Project context (.workgang/context/global.md)\n\n{g}")
    standing = _read(ctx / "standing.md", standing_budget).strip()
    if standing and standing != STANDING_TEMPLATE.strip():
        parts.append(f"## Standing decisions (.workgang/context/standing.md)\n\n{standing}")
    d, included, omitted = relevant_decisions(repo, store, task, budget)
    if d:
        note = (f"\n\n_{omitted} older related entries omitted; see .workgang/context/decisions.md if you need them._"
                if omitted else "")
        parts.append(f"## Decisions from this plan and the tasks this one builds on\n\n{d}{note}")
    if goal:
        parts.append(f"## Goal {goal.id}: {goal.title}\n\n{goal.body}")
    if plan:
        parts.append(f"## Plan {plan.id}: {plan.title}\n\n{plan.body}")
        siblings = [t for t in store.tasks(plan.id) if t.id != task.id]
        if siblings:
            lines = [f"- {t.id} [{t.kind}/{t.status}] {t.title}" + (f" (after {', '.join(t.depends_on)})" if t.depends_on else "")
                     for t in siblings]
            parts.append("## Other tasks in this plan\n\n" + "\n".join(lines))
    deps = [store.task(d) for d in task.depends_on]
    dep_lines = [f"### {t.id}: {t.title}\n\n{t.outcome or '(no outcome recorded)'}" for t in deps if t]
    if dep_lines:
        parts.append("## Outcomes of the tasks this one depends on\n\n" + "\n\n".join(dep_lines))
    parts.append(f"## This task\n\n{task.body or '(no description)'}")
    if task.consumes:
        parts.append(_contracts_section(repo, store, task))
    scope = task.scope or (plan.scope if plan else [])
    always = list(config.get("scope.always", [])) if config else [".workgang/reviews/**"]
    if scope:
        lines = "\n".join(f"- `{p}`" for p in scope)
        extra = "\n".join(f"- `{p}`" for p in always)
        parts.append(
            "## Your write scope\n\nThis repo is shared with other tasks running in parallel. Only change files "
            f"matching:\n\n{lines}\n\nAlways allowed:\n\n{extra}\n\nRead anything you like. File edits outside the "
            "scope are refused and become a request to the user, and the merge gate rejects any out-of-scope change "
            "(including ones made by shell commands). If the task genuinely needs a change elsewhere, call "
            "report_blocked and explain, or ask_user.")
    if task.kind == Kind.PLAN and config:
        groups = config.get("gate.scoped") or []
        if groups:
            listing = "\n".join(f"- {g.get('name', '')}: {', '.join(g.get('paths') or [])}" for g in groups)
            parts.append(f"## Packages in this repo (from the gate configuration)\n\n{listing}")
    if guide := KIND_GUIDANCE.get(task.kind):
        parts.append(f"## How to approach a {task.kind} task\n\n{guide}")
    notes_budget = int(config.get("notes.chars", 6000)) if config else 6000
    if notes := relevant_notes(store, task, notes_budget):
        parts.append("## Notes shared by other tasks\n\nSessions working on related tasks left these notes "
                     f"(newest last):\n\n{notes}")
    if handoff:
        parts.append("## Handoff from the previous session on this task\n\n"
                     "Earlier work on this task happened in another session; its worktree changes are already "
                     f"here. Its handoff:\n\n{handoff.strip()}")
        if now:
            parts.append(f"## What just happened\n\n{now.strip()}")
        parts.append(f"Your task id is `{task.id}`. Continue from the handoff.")
    else:
        if now:
            parts.append("## What happened since this task last ran\n\nThis task ran before in a session you "
                         "can't see. Its work so far is in this worktree (check `git log` and `git status`). "
                         f"Since then:\n\n{now.strip()}")
        parts.append(f"Your task id is `{task.id}`. " + ("Continue the task." if now else "Begin."))
    return "\n\n".join(parts)


def _contracts_section(repo: Path, store: Store, task: Task, limit: int = 6000) -> str:
    """The contracts a consumer builds on (T26/T95): each consumed file as it is on main, with its producer."""
    by: dict[str, list[str]] = {}
    for t in store.tasks():
        for e in t.produces:
            if t.id != task.id:
                by.setdefault(str(e.get("path")), []).append(t.id)
    blocks = []
    for path in task.consumes:
        try:
            text = _read(repo / path, limit).strip()
        except (OSError, UnicodeDecodeError):
            text = ""
        head = f"### `{path}`" + (f" (produced by {', '.join(by[path])})" if by.get(path) else "")
        blocks.append(f"{head}\n\n" + (f"```\n{text}\n```" if text else "_Not on main yet._"))
    return ("## Contracts you build on\n\nOther tasks hand you these files. Build against them as they are on main "
            "(shown below), and don't change them. If one changes while you work you are told, and your work is "
            "checked against the new version before it lands.\n\n" + "\n\n".join(blocks))


def relevant_notes(store: Store, task: Task, budget: int) -> str:
    """Shared notes from the task's plan and the tasks it builds on, newest kept within budget."""
    wanted = ancestors(store, task)
    notes = [n for n in store.notes(limit=2000)
             if n["plan_id"] == task.plan_id or n["task_id"] in wanted]
    kept: list[str] = []
    used = 0
    for n in reversed(notes):
        line = f"- {n['task_id']} [{n['kind']}]: {n['text']}"
        if used + len(line) > budget and kept:
            break
        kept.append(line[:budget])
        used += len(line)
    return "\n".join(reversed(kept))


def reviewer_prompt(repo: Path, store: Store, task: Task, files: list[str], main: str, config: Any = None) -> str:
    """The briefing for a read-only reviewer session on a finished task's branch."""
    ctx = repo / ".workgang" / "context"
    parts = [f"# Review the change for task {task.id}: {task.title}",
             "You are a code reviewer. Another session did this task in this worktree and says it is finished. "
             "Before Workgang's merge gate runs the project's checks, decide whether the change does what the task "
             "asks, correctly and safely. You are read-only: read files and use `git diff`, `git log` and `git show`; "
             "you can't edit or run anything else."]
    if standing := _read(ctx / "standing.md", 6000).strip():
        if standing != STANDING_TEMPLATE.strip():
            parts.append(f"## Standing decisions\n\n{standing}")
    parts.append(f"## The task\n\n{task.body or '(no description)'}")
    if task.outcome:
        parts.append(f"## The author's summary\n\n{task.outcome}")
    listing = "\n".join(f"- {f}" for f in files[:200]) + ("\n- …" if len(files) > 200 else "")
    parts.append(f"## Changed files (vs {main})\n\n{listing}\n\nSee the full change with `git diff {main}...HEAD`.")
    parts.append(
        "## What to check\n\n"
        "- The acceptance criteria are met; nothing asked for is missing.\n"
        "- Correctness: logic errors, unhandled cases, broken error handling, races.\n"
        "- Tests cover the change and would fail without it. Tests weren't weakened or skipped.\n"
        "- No secrets, debug leftovers, unrelated changes or files that shouldn't be committed.\n\n"
        "Ignore style nits and matters of taste. Ask for changes only for problems worth another round.\n\n"
        "Finish by calling `submit_review` with verdict `approve`, or `changes` and specific comments (file, "
        "what's wrong, what to do).")
    return "\n\n".join(parts)


def _draft_text(t: Task) -> str:
    """One proposed task, as the plan critic reads it."""
    lines = [f"### {t.id} · {t.title} ({t.kind}, estimate {t.estimate:g})"]
    if t.depends_on:
        lines.append(f"- depends on: {', '.join(t.depends_on)}")
    lines.append(f"- write scope: {', '.join(t.scope) if t.scope else '(none: the plan default, or anywhere)'}")
    if t.sizing:
        lines.append("- sizing: " + ", ".join(f"{k} {v}" for k, v in t.sizing.items()))
    if t.produces:
        lines.append(f"- produces: {', '.join(str(c.get('path')) for c in t.produces)}")
    if t.consumes:
        lines.append(f"- consumes: {', '.join(t.consumes)}")
    for c in t.acceptance:
        lines.append(f"- acceptance check `{c.get('id')}` ({c.get('kind')}): "
                     f"{c.get('command') or c.get('description') or ''}".rstrip())
    lines.append("")
    lines.append(t.body.strip() or "(no description)")
    return "\n".join(lines)


def critique_prompt(repo: Path, store: Store, planner: Task, drafts: list[Task], lint: dict[str, Any] | None,
                    config: Any = None) -> str:
    """The briefing for the read-only plan critic (T22): a fresh session that looks for what a planner's
    proposal misses. It reports objections through ``submit_review``; it never edits or decides the plan."""
    ctx = repo / ".workgang" / "context"
    parts = [f"# Critique the proposed plan from {planner.id}: {planner.title}",
             "You are an independent plan critic. A planning session proposed the tasks below; a person will "
             "approve, change or reject them. Before they do, find what the proposal gets wrong or leaves out. "
             "You are read-only: read files, search the repository and use `git log` / `git show` to check the "
             "plan against the code. You can't edit anything, and you don't approve or reject the plan: your "
             "objections are shown to the person next to the proposal."]
    if glob := _read(ctx / "global.md", 4000).strip():
        if glob != GLOBAL_TEMPLATE.strip():
            parts.append(f"## Project context\n\n{glob}")
    if standing := _read(ctx / "standing.md", 6000).strip():
        if standing != STANDING_TEMPLATE.strip():
            parts.append(f"## Standing decisions\n\n{standing}")
    parts.append(f"## What the planner was asked\n\n{planner.body or '(no description)'}")
    budget = 60_000
    shown: list[str] = []
    for t in drafts:
        text = _draft_text(t)
        if budget - len(text) < 0:
            shown.append(f"… and {len(drafts) - len(shown)} more task(s), not shown (too long).")
            break
        budget -= len(text)
        shown.append(text)
    parts.append("## The proposed tasks\n\n" + ("\n\n".join(shown) or "(none)"))
    findings = (lint or {}).get("findings") or []
    if findings:
        listing = "\n".join(f"- {f.get('severity')} {f.get('rule')}: {f.get('message')}" for f in findings[:60])
        parts.append("## Plan lint already reports\n\n" + listing + "\n\nDon't repeat these.")
    parts.append(
        "## What to look for\n\n"
        "- Missing migration or compatibility work (data, file formats, APIs, config, old clients).\n"
        "- Missing tests, or acceptance checks that wouldn't catch the task being done wrong.\n"
        "- Unclear interfaces between tasks: who produces what another task consumes, and in what form.\n"
        "- Hidden shared files: tasks that will edit the same files without a dependency between them, or "
        "write scopes that miss files the work needs.\n"
        "- Tasks too big to finish in one session, or too small to be worth one.\n"
        "- Unstated assumptions, and decisions a person should make before the work starts.\n\n"
        "Be specific: name the task id, what's wrong and what to change. Skip matters of taste and anything "
        "the plan already covers.\n\n"
        "Finish by calling `submit_review` once: verdict `changes` with your objections as the comments (one "
        "per line, starting with the task id), or verdict `approve` if you found nothing worth raising. The "
        "verdict is advisory and only tells the person whether you had objections.")
    return "\n\n".join(parts)


def render_status(store: Store) -> str:
    """Generated .workgang/STATUS.md: a readable snapshot of all goals, plans and tasks."""
    from .dag import progress

    icons = {"done": "✅", "running": "🔄", "needs_input": "🙋", "error": "❌", "ready": "▶️",
             "blocked": "⏸️", "waiting_external": "⏳", "merging": "🔀", "draft": "📝",
             "rejected": "🚫", "cancelled": "🗑️"}
    lines = [f"# Status\n\n_Generated by Workgang {time.strftime('%Y-%m-%d %H:%M')}. Do not edit._\n"]
    plans = store.plans()
    for g in store.goals():
        gtasks = [t for p in plans if p.goal_id == g.id for t in store.tasks(p.id)]
        pr = progress(gtasks)
        lines.append(f"## {g.id} · {g.title} — {pr['fraction']:.0%}\n")
        for p in [p for p in plans if p.goal_id == g.id]:
            lines.append(f"### {p.id} · {p.title}\n")
            for t in store.tasks(p.id):
                dep = f" ← {', '.join(t.depends_on)}" if t.depends_on else ""
                lines.append(f"- {icons.get(str(t.status), '')} **{t.id}** {t.title} _({t.kind}, {t.status})_{dep}")
            lines.append("")
    return "\n".join(lines) + "\n"
