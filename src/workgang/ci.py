"""Running Workgang as a CI step (G2, T66). An optional extra: local runs never reach this code.

``workgang run --ci`` (or ``WORKGANG_CI=1``; the action sets it) turns on what a one-shot,
ephemeral runner needs and a person at a terminal doesn't:

- refusals before any session starts: no state snapshot without ``--fresh``, an unattended run without a task
  and a spending cap, ``subscription`` auth;
- ``--max-minutes``: stop at a deadline, put interrupted tasks back to ready and keep their work;
- work-in-progress branches pushed to ``refs/workgang-wip/<task>`` on the remote and fetched back on the next
  runner, and agent sessions forgotten (their transcripts were on the old machine), so a task carries on from
  its branch with a full briefing;
- exit codes a workflow can branch on, a job summary (``GITHUB_STEP_SUMMARY``) and annotations.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .models import TERMINAL, Mode, Status

if TYPE_CHECKING:
    from .engine import Engine

WIP_PREFIX = "refs/workgang-wip/"
EXIT_DONE, EXIT_ERROR, EXIT_WAITING = 0, 1, 2
WAITING = {Status.NEEDS_INPUT, Status.WAITING_EXTERNAL, Status.PR_OPEN}
SESSION_GONE = ("This run is on a new machine, so your previous session is not available. Your earlier work is "
                "on this task's branch in the current worktree: check `git log` and the files, then continue.")


def in_ci(flag: bool = False, env: dict[str, str] | None = None) -> bool:
    """CI mode is opt-in: ``--ci`` (the action passes it) or ``WORKGANG_CI=1``. ``CI`` alone doesn't turn it on, so
    scripts and tests that already call ``workgang run`` inside some CI job keep today's behaviour."""
    if flag:
        return True
    v = (os.environ if env is None else env).get("WORKGANG_CI", "")
    return v.strip().lower() not in ("", "0", "false", "no")


class CIRefusal(Exception):
    """A reason not to start a CI run, phrased for the person reading the job log."""


def missing_state() -> CIRefusal:
    return CIRefusal("no saved state was restored (.workgang/state.db is missing). Starting fresh would run every "
                     "finished task again. Restore the snapshot, or pass --fresh (the action's `fresh: true`) "
                     "for the very first run.")


def preflight(engine: Engine, mode: Mode, had_state: bool, fresh: bool) -> None:
    """Checks before any session starts. Raises CIRefusal."""
    if not had_state and not fresh:
        raise missing_state()
    auth = str(engine.config.get("claude.auth", "api_key") or "api_key")
    if auth == "subscription":
        raise CIRefusal('claude.auth = "subscription" is a personal claude.ai login and is not allowed in CI. '
                        'Use "api_key" with an ANTHROPIC_API_KEY secret, or "endpoint".')
    if mode == Mode.UNATTENDED:
        caps = engine.caps(str(Mode.UNATTENDED))
        if not caps["max_tasks"] or not caps["max_usd"]:
            raise CIRefusal("an unattended CI run needs both a task cap and a spending cap: set "
                            "[caps.unattended] max_tasks and max_usd in .workgang/config.toml, or pass "
                            "--max-tasks and --max-usd (the action's max-tasks / max-usd inputs).")


# ==== work in progress across runners ======================================================================
def _remote(engine: Engine) -> str:
    return str(engine.config.get("git.remote", "origin") or "origin")


def _has_remote(engine: Engine, remote: str) -> bool:
    return engine.git.run("remote", "get-url", remote, check=False).returncode == 0


def restore_wip(engine: Engine) -> list[str]:
    """Fetch work-in-progress branches saved by an earlier runner into local task branches that don't exist yet.
    Returns the task ids restored."""
    remote = _remote(engine)
    if not _has_remote(engine, remote):
        return []
    p = engine.git.run("ls-remote", remote, f"{WIP_PREFIX}*", check=False)
    if p.returncode != 0:
        return []
    live = {t.id for t in engine.store.tasks() if t.status not in TERMINAL}
    restored = []
    for line in p.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2 or not parts[1].startswith(WIP_PREFIX):
            continue
        tid = parts[1][len(WIP_PREFIX):]
        br = engine.git.branch(tid)
        if tid not in live or engine.git.run("rev-parse", "--verify", "--quiet", f"refs/heads/{br}",
                                             check=False).returncode == 0:
            continue
        if engine.git.run("fetch", "--no-tags", remote, f"{parts[1]}:refs/heads/{br}", check=False).returncode == 0:
            restored.append(tid)
    return restored


def forget_sessions(engine: Engine) -> list[str]:
    """A hosted runner is a new machine each time: agent sessions from earlier runs can't be resumed. Clear them so
    the next start sends a full briefing; tasks that were waiting on an answer keep it as their pending message."""
    forgotten = []
    for t in engine.store.tasks():
        if t.session_id and t.status not in TERMINAL:
            msg = t.pending_message
            engine.store.update_task(t.id, session_id=None,
                                     pending_message=f"{SESSION_GONE}\n\n{msg}" if msg else SESSION_GONE)
            forgotten.append(t.id)
    return forgotten


def save_wip(engine: Engine) -> list[str]:
    """Commit what live tasks left in their worktrees and push their branches to ``refs/workgang-wip/<task>``;
    delete the refs of tasks that have finished. Returns the task ids pushed."""
    remote = _remote(engine)
    if not _has_remote(engine, remote):
        return []
    pushed = []
    for t in engine.store.tasks():
        br = engine.git.branch(t.id)
        if t.status in TERMINAL:
            continue
        if engine.git.worktree_exists(t.id):
            wt = engine.git.worktree_path(t.id)
            engine.git.run("add", "-A", cwd=wt, check=False)
            engine.git.run("commit", "-q", "--no-verify", "-m", f"workgang: work in progress on {t.id} (CI run ended)",
                           cwd=wt, check=False)
        if engine.git.run("rev-parse", "--verify", "--quiet", f"refs/heads/{br}", check=False).returncode != 0:
            continue
        if engine.git.run("push", "--no-verify", "--force", remote, f"refs/heads/{br}:{WIP_PREFIX}{t.id}",
                          check=False).returncode == 0:
            pushed.append(t.id)
    p = engine.git.run("ls-remote", remote, f"{WIP_PREFIX}*", check=False)
    done = {t.id for t in engine.store.tasks() if t.status in TERMINAL}
    for line in p.stdout.splitlines() if p.returncode == 0 else []:
        ref = line.split()[-1]
        if ref.startswith(WIP_PREFIX) and ref[len(WIP_PREFIX):] in done:
            engine.git.run("push", "--no-verify", remote, f":{ref}", check=False)
    return pushed


async def finish_task(engine: Engine, task_id: str | None) -> None:
    """``--pr``: if following up the pull request made its task ready (CI failed, review feedback), run that task's
    session to the end, landing included, without starting anything else."""
    import asyncio
    t = engine.store.task(task_id) if task_id else None
    if t is None or t.status != Status.READY:
        return
    await engine.start(t.id)
    while engine.running or engine.inflight:
        await asyncio.gather(*list(engine.running.values()), *list(engine.inflight), return_exceptions=True)


# ==== outcome ===============================================================================================
@dataclass
class Outcome:
    code: int
    counts: dict[str, int] = field(default_factory=dict)
    finished: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    waiting: list[tuple[str, str]] = field(default_factory=list)
    inbox: list[dict[str, Any]] = field(default_factory=list)
    spend_usd: float = 0.0
    cap: str | None = None
    stopped_at_deadline: bool = False


def snapshot(engine: Engine) -> dict[str, tuple[str, float]]:
    return {t.id: (str(t.status), float(t.cost_usd or 0.0)) for t in engine.store.tasks()}


def outcome(engine: Engine, mode: Mode, before: dict[str, tuple[str, float]], stopped: bool = False) -> Outcome:
    tasks = engine.store.tasks()
    counts: dict[str, int] = {}
    for t in tasks:
        counts[str(t.status)] = counts.get(str(t.status), 0) + 1
    finished = [t.id for t in tasks if t.status == Status.DONE and before.get(t.id, ("",))[0] != str(Status.DONE)]
    errors = [(t.id, t.error or t.title) for t in tasks if t.status == Status.ERROR]
    waiting = [(t.id, str(t.status)) for t in tasks if t.status in WAITING]
    spend = sum(float(t.cost_usd or 0.0) - before.get(t.id, ("", 0.0))[1] for t in tasks)
    inbox = [{"id": i.id, "task": i.task_id, "type": str(i.type), "title": str(i.payload.get("question") or i.payload.get("title")
                                                                         or i.payload.get("reason") or "")[:200]}
             for i in engine.store.inbox()]
    cap = engine.caps_status(mode)["reached"] if mode != Mode.PAUSED else None
    live = [t for t in tasks if t.status not in TERMINAL and t.status != Status.DRAFT]
    if errors or cap:
        code = EXIT_ERROR
    elif live or inbox or stopped:
        code = EXIT_WAITING
    else:
        code = EXIT_DONE
    return Outcome(code, counts, finished, errors, waiting, inbox, round(spend, 4), cap, stopped)


def summary_markdown(o: Outcome) -> str:
    verdict = {EXIT_DONE: "Nothing left to do.", EXIT_WAITING: "Waiting on you or on open pull requests.",
               EXIT_ERROR: "Stopped on an error or a cap."}[o.code]
    lines = ["## Workgang run", "", verdict, ""]
    if o.stopped_at_deadline:
        lines += ["Stopped at the --max-minutes deadline; interrupted tasks carry on next run.", ""]
    if o.cap:
        lines += [f"**Cap reached:** {o.cap}", ""]
    lines += [f"Finished this run: {', '.join(o.finished) or 'none'}  ", f"Spend this run: ${o.spend_usd:.2f}", ""]
    if o.counts:
        lines += ["| Status | Tasks |", "|---|---|", *[f"| {k} | {v} |" for k, v in sorted(o.counts.items())], ""]
    if o.errors:
        lines += ["### Errors", "", *[f"- **{tid}**: {msg[:300]}" for tid, msg in o.errors], ""]
    if o.inbox:
        lines += ["### Waiting on you", "",
                  *[f"- #{i['id']} {i['type']} on {i['task']}" + (f": {i['title']}" if i["title"] else "")
                    for i in o.inbox], ""]
    return "\n".join(lines) + "\n"


def report(o: Outcome, env: dict[str, str] | None = None) -> None:
    """Write the job summary and annotations when running in GitHub Actions."""
    env = os.environ if env is None else env
    path = env.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(summary_markdown(o))
    if env.get("GITHUB_ACTIONS"):
        for tid, msg in o.errors:
            print(f"::error title=Workgang {tid}::{annotation(msg)}")
        if o.cap:
            print(f"::error title=Workgang cap::{annotation(o.cap)}")
        for i in o.inbox:
            print(f"::warning title=Workgang {i['task']} needs you::{annotation(i['type'] + ' ' + i['title'])}")


def annotation(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")[:1000]
