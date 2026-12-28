"""The Workgang engine: owns the store, schedules tasks, runs sessions and merges their work."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import context as ctxmod
from . import auth, contracts, dag, evidence, faults, integration, ledger, merge, permissions, planlint, procs, profiles, redact, scopes, specs
from .config import DEFAULT_TOML, Config
from .gitops import Git, GitError, WorktreeTampered
from .models import (ACTIVE, HUMAN_KINDS, TERMINAL, Goal, InboxType, Kind, Mode, Plan, Status, Task)
from .questions import answer_of, format_answers
from .github import GitHubCli, GitHubError
from .models import EFFORTS, normalise_sizing
from .notify import Hooks, Notifier
from .runner import (AgentBackend, Bridge, BridgeHost, Capabilities, Session, SessionEvent, SessionSpec, Timeouts,
                     default_backend_name, drive, fallback_model, make_backend, profile_backend, record,
                     setup_problem, to_result)
from .store import CANCEL_TAKEOVER, CANCEL_USER, Store

log = logging.getLogger("workgang")
# a write refused because the disk is full (git, the OS or SQLite say it their own way; T91)
_DISK_FULL = re.compile(r"No space left on device|unable to write file|disk is full|out of disk ?space|ENOSPC", re.IGNORECASE)

GITIGNORE_LINES = [".workgang/state.db", ".workgang/state.db-*", ".workgang/STATUS.md", ".workgang/uploads/",
                   ".workgang/evidence/"]
UNATTENDED_KINDS = {Kind.BUILD, Kind.PLAN}
URGENT_DOWNSTREAM_DEFAULT = 3     # notify.urgent_downstream: tasks waiting behind an inbox item to call it urgent
DUPLICATE_SIMILARITY = 0.5        # word overlap (Jaccard) above which two open items are suggested as duplicates
_STOPWORDS = {"the", "and", "for", "should", "which", "what", "with", "this", "that", "use", "you", "are",
              "can", "how", "does", "from", "will", "into", "our", "its", "there", "they", "have", "has"}

# ---- scheduling reasons -----------------------------------------------------------------------
# Every task that is not running carries one machine-readable reason saying why (see Engine.schedule).
# A reason is a plain dict: {"rule", "label", "text", "tasks", "inbox", "detail"}. ``rule`` is a stable
# name from REASON_RULES; ``tasks`` names the tasks it waits on (dependencies, overlapping scopes) and
# ``inbox`` the open inbox items it waits on. New scheduling policies add a rule here and return
# reasons built with ``sched_reason``; clients fall back to ``text`` for rules they don't know.
REASON_RULES: dict[str, str] = {
    "starting": "Starting",                    # picked by the scheduler; starts on its next pass
    "blocked_by": "Blocked",                   # dependencies not done (tasks = the unfinished ones)
    "scope_overlap": "Scope overlap",          # a running/starting task may write the same files
    "concurrency_limit": "Concurrency limit",  # all max_parallel slots are taken
    "reserved_slot": "Slot reserved",          # the free slot is kept for a short task that unblocks others
    "needs_human": "Needs you",                # an open question, review or permission (inbox = items)
    "waiting_external": "Waiting for data",    # an external task waiting to be resolved by hand
    "draft": "Draft",                          # proposed by a planner, waiting for plan approval
    "mode_kind": "Not in this mode",           # the current mode does not start this kind of task
    "cap_reached": "Cap reached",              # mode task/spending cap or daily budget reached
    "budget_reached": "No budget left",        # the task's own spending budget is used up
    "paused": "Paused",                        # the scheduler is in paused mode
    "usage_limit": "Usage limit",              # waiting out a provider usage limit
    "retry_wait": "Retrying soon",             # the connection dropped during its last session; retried after a pause
    "auth": "Sign-in problem",                 # the runner has no usable credentials / model
    "backend_unsupported": "Agent can't run",  # the task's agent lacks a capability this mode needs (T40)
    "not_on_main": "Checkout off main",        # the primary checkout is not on the main branch
    "taken_over": "Taken over",                # the user is driving the task in a terminal
    "merging": "Merging",                      # in the merge gate
    "pr_open": "Pull request open",            # landed as a pull request; waiting for it to merge
    "error": "Error",                          # failed; needs a retry or another action
    "finished": "Finished",                    # done, rejected or cancelled
}


# Ranking rules, in the order candidates() applies them. A starting task's reason names the rule that put
# it ahead of the first task left waiting for a slot (detail ``ranked_by``/``ranked_against``), and a
# task waiting for a slot names the rule that put the last starter ahead of it.
RANK_RULES: dict[str, str] = {
    "human_first": "needs you, and attended mode runs those first",
    "plan_priority": "higher plan priority",
    "priority": "higher task priority",
    "deadline": "overdue deadline",
    "critical_path": "longer remaining critical path",
    "unblocks": "more unfinished work waits on it",
    "age": "created earlier",
}
# A task this short (estimate) with unfinished work waiting on it may use a slot reserved by
# ``limits.reserve_for_unblockers``.
UNBLOCKER_MAX_ESTIMATE = 1.0
# T45: the non-dollar budget dimensions a run is limited by while it runs, in words, and the least allowance worth
# starting a session with (a second, a turn, a token)
_DIM_WORDS = {"usd": "spending", "tasks": "tasks", "minutes": "wall-clock time", "turns": "model turns",
              "tokens": "tokens"}
_MIN_ALLOWANCE = {"minutes": 1 / 60, "turns": 1, "tokens": 1}


def _amount(dim: str, n: float) -> str:
    if dim == "usd":
        return f"${n:.2f}"
    if dim == "minutes":
        return f"{n:.1f} min"
    return f"{int(n)} {dim}"


def _cap_text(scope: str, dim: str, used: float, cap: float, uncharged: int = 0) -> str:
    """How a reached cap is described: "unattended task cap reached (3 of 3 tasks)", "daily token cap reached..."."""
    name = {"usd": "spending", "tasks": "task", "minutes": "wall-clock", "turns": "turn", "tokens": "token"}[dim]
    if dim == "usd" and uncharged:
        return (f"{scope} spending cap reached: {uncharged} run(s) with an unknown cost and no dollar allowance "
                f"count as the whole cap (${cap:.2f})")
    if dim == "tasks":
        return f"{scope} {name} cap reached ({int(used)} of {int(cap)} tasks)"
    return f"{scope} {name} cap reached ({_amount(dim, used)} of {_amount(dim, cap)})"


def deciding_rule(ahead: tuple[Any, ...], behind: tuple[Any, ...]) -> str:
    """The RANK_RULES name of the first rank-key component that tells two candidates apart."""
    for name, a, b in zip(RANK_RULES, ahead, behind):
        if a != b:
            return name
    return "age"


def sched_reason(rule: str, text: str, tasks: list[str] | None = None, inbox: list[int] | None = None,
                 **detail: Any) -> dict[str, Any]:
    """Build a scheduling reason. ``rule`` must be a key of REASON_RULES."""
    assert rule in REASON_RULES, rule
    return {"rule": rule, "label": REASON_RULES[rule], "text": text, "tasks": list(tasks or []),
            "inbox": list(inbox or []), "detail": detail}


class SessionLimiter:
    """Watches one session against its non-dollar allowance (T45): ``allowance`` maps ``minutes``, ``turns`` and
    ``tokens`` to ``(what is left, which cap)``. Turns are the larger of the agent's own count (its ``usage``
    events) and the tool calls seen, so an agent that reports turns late, or never, is still counted. Tokens come only
    from ``usage`` events: an agent that reports them at the end of the run is checked then. The first allowance used
    up is ``hit``; the engine stops the session and parks the task."""

    def __init__(self, allowance: dict[str, tuple[float, str]]):
        self.allowance = allowance
        self.reported_turns = 0
        self.tool_calls = 0
        self.tokens = 0
        self.hit: dict[str, Any] | None = None

    @property
    def turns(self) -> int:
        return max(self.reported_turns, self.tool_calls)

    def _check(self, dim: str, used: float) -> dict[str, Any] | None:
        if self.hit is not None or dim not in self.allowance:
            return None
        left, source = self.allowance[dim]
        if dim == "minutes" or used > left:
            self.hit = {"cap": f"{source}_{dim}", "dimension": dim, "used": used, "limit": round(left, 4),
                        "text": f"it used up its {_DIM_WORDS[dim]} ({_amount(dim, used)} of the "
                                f"{_amount(dim, left)} allowed by the {source} cap)"}
            return self.hit
        return None

    def observe(self, ev: SessionEvent) -> dict[str, Any] | None:
        """Count one event; the allowance it used up (once), else None."""
        if ev.event == "tool_requested":
            self.tool_calls += 1
        elif ev.event == "usage":
            self.reported_turns = max(self.reported_turns, int(ev.payload.get("turns") or 0))
            self.tokens = max(self.tokens, sum(int(ev.payload.get(k) or 0) for k in
                                               ("input_tokens", "output_tokens", "cache_read_tokens",
                                                "cache_write_tokens")))
        else:
            return None
        return self._check("turns", self.turns) or self._check("tokens", self.tokens)

    def timed_out(self) -> dict[str, Any] | None:
        """The wall-clock allowance ran out (called by the engine's timer)."""
        if "minutes" not in self.allowance:
            return None
        return self._check("minutes", self.allowance["minutes"][0])


class Schedule:
    """One scheduling decision: which tasks start now, and why every other non-running task does not."""

    def __init__(self) -> None:
        self.start: list[str] = []                     # in start order
        self.reasons: dict[str, dict[str, Any]] = {}   # task id -> reason (running tasks have none)
        self.running: list[str] = []                   # tasks counted as running
        self.capacity: str | None = None               # why no new session can start at all, if so

    def waiting_on(self, task_id: str) -> list[str]:
        """Tasks that are (transitively) held up by ``task_id``: their reason names it, or a task that does."""
        out: list[str] = []
        frontier = [task_id]
        while frontier:
            cur = frontier.pop()
            for tid, r in self.reasons.items():
                if r["rule"] in ("blocked_by", "scope_overlap") and cur in r["tasks"] and tid not in out \
                        and tid != task_id:
                    out.append(tid)
                    frontier.append(tid)
        return sorted(out)


# git could not read a file another process still holds open (Windows), or was refused it for a moment
_FILE_BUSY = re.compile(r"unable to access '|being used by another process|Permission denied", re.IGNORECASE)
GIT_BUSY_RETRIES = 3
TAMPERED = "worktree_tampered"   # the inbox item kind for a refused, redirected worktree .git file (C1)


class Engine:
    def __init__(self, repo: Path | str, runner: AgentBackend | None = None, config: Config | None = None):
        self.repo = Path(repo).resolve()
        self.fdir = self.repo / ".workgang"
        self.fdir.mkdir(parents=True, exist_ok=True)
        procs.raise_nofile()   # T77: macOS starts processes with 256 open files; parallel sessions need more
        self.config = config or Config.load(self.repo)
        wt_root = self.config.get("git.worktree_root") or None
        self.git = Git(self.repo, self.config.get("git.main_branch", "main"), Path(wt_root) if wt_root else None)
        self.git.on_tampered = self._worktree_tampered   # C1: a redirected worktree .git file parks its task
        self.store = Store(self.fdir / "state.db")
        self.store.redactor = redact.for_config(lambda: self.config)   # secrets redacted on event write (T12)
        # the default agent backend (T38 decision 5: agents.default, or the claude.runner alias)
        self.runner: AgentBackend = runner or make_backend(default_backend_name(self.config), self.config)
        if not callable(getattr(self.runner, "start", None)):
            raise TypeError("Engine needs an AgentBackend (runner.protocol); wrap an old Runner in a backend")
        self.running: dict[str, asyncio.Task[Any]] = {}
        # every run coroutine until it fully ends: a run leaves `running` when its session ends, but goes on
        # to review and merge its work, which wait_idle must also wait for
        self.inflight: set[asyncio.Task[Any]] = set()
        self.merge_lock = asyncio.Lock()
        self.merger = merge.MergeOps(self)
        self.integrator = integration.Integrator(self)   # integration candidates (T19); idle unless configured
        self.integration_lock = self.integrator.lock
        self._resume: list[tuple[str, str]] = []    # what recover() found to carry on with (merge.reconcile)
        self.wake = asyncio.Event()
        self.warnings: list[str] = list(getattr(self.config, "warnings", []))   # e.g. no security.profile (T34)
        self._status_dirty = True
        self._loop_task: asyncio.Task[Any] | None = None
        self.live_waits: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._on_main: dict[str, str] = {}            # consumed contract paths on main -> blob (last refresh, T26)
        self.sessions: dict[str, Session] = {}        # running backend sessions, by task id
        self._reclaim: dict[str, str] = {}             # task id -> storage error that lost its run's end (T10)
        self._git_busy_count: dict[str, int] = {}      # task id -> results lost to a busy git in a row (T91)
        self._backends: dict[str, AgentBackend] = {}  # per [agents.<name>] profile
        self._stop_by: dict[str, str] = {}            # why a run is being stopped: user | takeover
        self._cap_hits: dict[str, dict[str, Any]] = {}  # task id -> allowance its last run used up (T45)
        self._tampered: dict[str, tuple[str, str]] = {}  # task id -> (worktree, detail): a refused .git file (C1)
        self._aloop: asyncio.AbstractEventLoop | None = None   # the scheduler's loop, for calls from git's threads
        if self.config.get("gate.reviewer") or self.config.get("gate.reviewer_agent"):
            self.reviewer_backend()                   # T38 decision 4: refuse a reviewer that can't review
        if self.config.get("plan.critique"):
            self.critic_backend()                     # T22: the plan critic is a read-only reviewer too
        self.github: Any = None                       # GitHubCli, created on first use (tests inject a fake)
        self._last_pr_poll = 0.0
        # CI mode (G2): sessions from earlier runners are gone, so PR review feedback starts a fresh, fully briefed
        # session instead of going to the inbox. Off for local runs, where a missing session means a person
        # finished the task by hand.
        self.feedback_without_session = False
        self.notifier = Notifier(lambda: self.config, self._task_title,
                                 lambda text: self.store.emit("warning", {"text": text}, persist=False))
        self.store.listeners.append(self._on_store_event)
        self.store.listeners.append(self.notifier.on_event)
        # automation hooks (T54): selected events as redacted JSON to [hooks] webhook_url
        self.hooks = Hooks(lambda: self.config, self.repo.name, self.store.redactor,
                           lambda text: self.store.emit("warning", {"text": text}, persist=False))
        self.store.listeners.append(self.hooks.on_event)

    # ==== setup ================================================================================
    def init_project(self) -> None:
        """Create .workgang/ scaffolding in the repo and commit it on main."""
        self.warnings = self.git.ensure_ready()
        cfg = self.fdir / "config.toml"
        created: list[Path] = []
        if not cfg.exists():
            cfg.write_text(DEFAULT_TOML, encoding="utf-8", newline="\n")
            created.append(cfg)
        created += ctxmod.ensure_context_files(self.repo)
        gi = self.repo / ".gitignore"
        existing = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
        missing = [ln for ln in GITIGNORE_LINES if ln not in existing]
        if missing:
            with gi.open("a", encoding="utf-8", newline="\n") as f:
                if existing and existing[-1].strip():
                    f.write("\n")
                f.write("# Workgang runtime state\n" + "\n".join(missing) + "\n")
            created.append(gi)
        claude_md = self.repo / "CLAUDE.md"
        text = claude_md.read_text(encoding="utf-8") if claude_md.exists() else ""
        for old in ctxmod.OLD_POINTERS:
            text = text.replace(old, ctxmod.CLAUDE_POINTER)
        if ctxmod.CLAUDE_POINTER not in text:
            text = text.rstrip("\n") + ("\n\n" if text.strip() else "") + ctxmod.CLAUDE_POINTER + "\n"
        if not claude_md.exists() or text != claude_md.read_text(encoding="utf-8"):
            claude_md.write_text(text, encoding="utf-8", newline="\n")
            created.append(claude_md)
        self.config = Config.load(self.repo)
        ctx = self.fdir / "context"
        to_commit = [p for p in [cfg, gi, claude_md, ctx / "global.md", ctx / "decisions.md", ctx / "standing.md"]
                     if p.exists()]
        self._commit_main(to_commit, "workgang: initialise project")

    def sync_from_files(self) -> None:
        """Import spec files into the DB (spec fields only; runtime state is kept)."""
        goals, plans, tasks = specs.load_all(self.repo)
        for g in goals:
            self.store.upsert_goal(g)
            self.store.bump_counter_to("G", specs.numeric_suffix(g.id))
        for p in plans:
            self.store.upsert_plan(p)
            self.store.bump_counter_to("P", specs.numeric_suffix(p.id))
        for t in tasks:
            self.store.bump_counter_to("T", specs.numeric_suffix(t.id))
            cur = self.store.task(t.id)
            if cur is None:
                t.status = Status.BLOCKED
                self.store.insert_task(t)
            else:
                changes = {k: getattr(t, k) for k in ("title", "body", "depends_on", "priority", "estimate", "kind",
                                                      "scope", "model", "effort", "agent", "deadline",
                                                      "acceptance", "produces", "consumes", "sizing")
                           if getattr(cur, k) != getattr(t, k)}
                if changes:
                    self.store.update_task(t.id, **changes)
        for t in tasks:
            if t.deadline and specs.deadline_ts(t.deadline) is None:
                self.warnings.append(f"task {t.id}: deadline {t.deadline!r} is not an ISO date or date-time; ignored")
        try:
            dag.validate(self.store.tasks())
        except ValueError as e:
            self.warnings.append(f"task graph problem: {e}")
        everything = self.store.tasks()
        for _rule, tid, _rel, msg, _hint in contracts.lint(everything, everything, self.effective_scope):
            self.warnings.append(f"task {tid}: {msg}")

    def recover(self) -> None:
        """Reconcile tasks left mid-flight by a previous process. Open merge operations come first: each is checked
        against the repository and rolled back, recorded or resumed (``MergeOps.reconcile``); the resumptions start
        on the next tick, before any session. A task merging with no operation whose work is already on main is
        finished; other active tasks go back to ready, except a session that died waiting for the answer to a live
        question: that task waits for the answer (needs_input). Runs the dead process never ended are closed as
        interrupted, and branches left behind by cancelled or rejected tasks are deleted (T9)."""
        try:
            self._resume = self.merger.reconcile()
        except GitError as e:
            self._resume = []
            self.warnings.append(f"could not reconcile merge operations: {e}")
        self._close_dead_runs()
        open_ops = {op["task_id"] for op in self.store.merge_ops(open_only=True)}
        finishing = {ref for kind, ref in self._resume if kind == "finish"}
        for t in self.store.tasks():
            if t.id in open_ops or t.id in finishing:
                continue
            asked = [it for it in self.store.inbox(task_id=t.id) if it.type == InboxType.QUESTION]
            if t.status == Status.RUNNING and asked and not t.taken_over:
                for it in asked:    # nobody is waiting live any more: the answer resumes the session
                    if it.payload.get("live"):
                        self.store.update_inbox_payload(it.id, live=False)
                self.store.set_status(t.id, Status.NEEDS_INPUT, actor="system", code="restart",
                                      reason="Workgang restarted while the session waited for an answer")
            elif t.status in ACTIVE:
                msg = ("Workgang restarted while you were working. Check the worktree state and continue the task."
                       if t.status == Status.RUNNING else
                       "Workgang restarted during the merge. Make sure everything is committed, then call complete_task again.")
                self.store.set_status(t.id, Status.READY, pending_message=msg if t.session_id else "",
                                      taken_over=False, actor="system", code="restart",
                                      reason=f"Workgang restarted while the task was {t.status}")
            elif t.taken_over:
                self.store.update_task(t.id, taken_over=False)
        try:   # T19: retention of failed integration candidates (never an open one)
            self.integrator.prune()
        except Exception as e:   # noqa: BLE001 - cleanup must never stop the start-up
            self.warnings.append(f"could not prune integration candidates: {e}")
        live = {t.id for t in self.store.tasks() if t.status not in TERMINAL} | open_ops | finishing
        try:
            removed = self.git.prune_orphans(live)
            if removed:
                log.info("pruned orphan worktrees: %s", removed)
            # a process that died between a cancel's status change and its clean-up, or a worktree deleted by
            # hand before the cancel, leaves the task's branch: a reopened task would start from that old work
            dead = {t.id for t in self.store.tasks() if t.status in (Status.CANCELLED, Status.REJECTED)}
            for tid in sorted((self.git.task_branches() & dead) - live):
                self.git.delete_branch(tid)
                self.store.emit("reconcile", {"code": "branch_deleted", "branch": self.git.branch(tid)},
                                task_id=tid, actor="system",
                                reason=f"deleted {self.git.branch(tid)}, left behind by a cancelled or rejected task")
        except GitError as e:
            self.warnings.append(str(e))

    def _close_dead_runs(self) -> None:
        """End the runs a killed process left open, with a session event saying so (the session is gone)."""
        with self.store._lock:
            rows = self.store.db.execute("SELECT id, task_id, session_id FROM runs WHERE ended_at IS NULL "
                                         "ORDER BY id").fetchall()
        for r in rows:
            self.store.emit("session", {"event": "interrupted", "reason": "Workgang stopped during the session",
                                        "by": "restart"},
                            task_id=r["task_id"], actor="system", session_id=r["session_id"] or "", run_id=r["id"])
            self.store.end_run(r["id"], result="interrupted")

    # ==== settings =============================================================================
    @property
    def mode(self) -> Mode:
        return Mode(self.store.get_setting("mode", Mode.ATTENDED.value))

    def set_mode(self, mode: Mode | str) -> None:
        self.store.set_setting("mode", Mode(mode).value)
        self.poke()

    @property
    def max_parallel(self) -> int:
        return int(self.store.get_setting("max_parallel", self.config.get("limits.max_parallel", 2)))

    @property
    def mailboxes(self) -> dict[str, Session]:
        """Running sessions that take messages, by task id (the pre-protocol name)."""
        return self.sessions

    def set_max_parallel(self, n: int) -> None:
        self.store.set_setting("max_parallel", max(0, int(n)))
        self.poke()

    @property
    def paused_until(self) -> float:
        return float(self.store.get_setting("paused_until", 0.0))

    def allow_for(self, task: Task) -> list[str]:
        """The configured allowlist for the task's kind. The user's grants are checked on top of it at each
        tool call (``authorize``), so revoking or expiring one takes effect at once."""
        return self.config.allow_list(str(task.kind))

    # ==== permission grants (T31) =============================================================
    def authorize(self, task_id: str, tool: str, args: dict[str, Any], *, cwd: Path, allow: list[str],
                  write_scope: list[str] | None = None, always: list[str] | None = None) -> tuple[bool, str]:
        """Workgang's decision for one tool call by a task's session: the allowlist, then the user's live grants
        for the task (its own, its plan's, the project's). A one-time grant is spent here; a grant that
        allowed the call is recorded as a ``grant_used`` event."""
        t = self.store.task(task_id)
        grants = self.store.grants_for(t) if t is not None else []
        ok, reason, relied = permissions.check_with_grants(tool, args, allow, cwd, write_scope, always, grants)
        if not ok or not relied:
            return ok, reason
        action = permissions.describe(tool, args)
        session = (t.session_id or "") if t is not None else ""
        for g in relied:
            if not self.store.use_grant(g.id, task_id=task_id, session_id=session, action=action):
                return False, f"grant #{g.id} is no longer valid; not in allowlist: {action}"
        return ok, reason

    def grant_permission(self, *, pattern: str = "", scope: str = "task", scope_ref: str = "", kind: str = "",
                         once: bool = False, tool: str = "", action: str = "", cwd: str = "",
                         expires_at: float | None = None, by: str = "", actor: str = "user", task_id: str = "",
                         inbox_id: int = 0, note: str = "") -> permissions.Grant:
        """Record a grant. Only a person grants: an agent (``actor`` anything but user) is refused. A persistent
        grant needs a narrow pattern (``permissions.validate_pattern``); a one-time grant is bound to one exact
        action (``permissions.canonical_action``) and working directory."""
        self._require_person(actor, "grant a permission")
        if scope not in permissions.GRANT_SCOPES:
            raise ValueError(f"scope must be one of {', '.join(permissions.GRANT_SCOPES)}")
        if scope == "task" and not scope_ref:
            scope_ref = task_id
        if scope == "plan" and not scope_ref and task_id:
            t = self.store.task(task_id)
            scope_ref = t.plan_id if t else ""
        if scope == "task" and self.store.task(scope_ref) is None:
            raise KeyError(f"no task {scope_ref!r}")
        if scope == "plan" and self.store.plan(scope_ref) is None:
            raise KeyError(f"no plan {scope_ref!r}")
        if scope == "project":
            scope_ref = ""
        if kind:
            kind = str(Kind(kind)) if kind != "reviewer" else kind
        if once:
            if not action or not tool:
                raise ValueError("a one-time grant needs the exact action it allows")
        else:
            pattern = permissions.validate_pattern(pattern)
            tool = pattern.split("(", 1)[0]
        if expires_at is not None and expires_at <= time.time():
            raise ValueError("an expiry must be in the future")
        t = self.store.task(task_id) if task_id else None
        g = permissions.Grant(scope=scope, scope_ref=scope_ref, kind=kind, tool=tool, pattern=pattern,
                              action=action if once else "", cwd=cwd if once else "", once=once,
                              expires_at=expires_at, granted_by=self._person(by), actor="user", task_id=task_id,
                              session_id=(t.session_id or "") if t else "", inbox_id=inbox_id, note=note[:500])
        out = self.store.insert_grant(g)
        self.poke()
        return out

    def list_grants(self, *, include_inactive: bool = False, task_id: str | None = None) -> list[dict[str, Any]]:
        """Grants as dicts (with ``state``: active, used, expired or revoked), newest first; ``task_id``: only
        those that apply to that task."""
        now = time.time()
        out = self.store.grants(active_only=not include_inactive, now=now)
        if task_id is not None:
            t = self.store.task(task_id)
            if t is None:
                raise KeyError(task_id)
            out = [g for g in out if g.applies_to(t.id, t.plan_id, str(t.kind))]
        return [g.to_dict(now) for g in reversed(out)]

    def revoke_grant(self, grant_id: int, by: str = "", actor: str = "user", reason: str = "") -> dict[str, Any]:
        """Revoke a grant; it stops matching at the next tool call. Only a person revokes through this method."""
        self._require_person(actor, "revoke a permission grant")
        return self.store.revoke_grant(int(grant_id), by=self._person(by), actor="user", reason=reason).to_dict()

    def granted_patterns(self) -> dict[str, list[str]]:
        """Live persistent project grants by task kind ("*" = every kind): the Settings page's summary."""
        out: dict[str, list[str]] = {}
        for g in self.store.grants(active_only=True, scope="project"):
            if not g.once:
                out.setdefault(g.kind or "*", []).append(g.pattern)
        return {k: sorted(set(v)) for k, v in out.items()}

    # ==== caps & budgets =======================================================================
    # Dollar caps (session, task, mode, daily) and, from T45, the same scopes for wall-clock minutes, model turns and
    # tokens, plus task counts per mode and per day. See docs/ledger-and-caps.md for the rules.
    def caps(self, mode: Mode | str) -> dict[str, Any]:
        mode = str(Mode(mode))
        base = dict(self.config.get(f"caps.{mode}", {}) or {})
        base.update(self.store.get_setting(f"caps:{mode}", {}))
        return {"max_tasks": int(base.get("max_tasks") or 0), "max_usd": float(base.get("max_usd") or 0.0),
                "max_minutes": float(base.get("max_minutes") or 0.0), "max_turns": int(base.get("max_turns") or 0),
                "max_tokens": int(base.get("max_tokens") or 0)}

    def set_caps(self, mode: Mode | str, max_tasks: int | None = None, max_usd: float | None = None,
                 max_minutes: float | None = None, max_turns: int | None = None,
                 max_tokens: int | None = None) -> None:
        mode = str(Mode(mode))
        cur = self.caps(mode)
        for key, value, kind in (("max_tasks", max_tasks, int), ("max_usd", max_usd, float),
                                 ("max_minutes", max_minutes, float), ("max_turns", max_turns, int),
                                 ("max_tokens", max_tokens, int)):
            if value is not None:
                cur[key] = max(kind(0), kind(value))
        self.store.set_setting(f"caps:{mode}", cur)
        self.poke()

    def reset_caps(self, mode: Mode | str) -> None:
        self.store.set_setting(f"caps_reset:{Mode(mode)}", time.time())
        self.store.emit("caps_reset", {"mode": str(Mode(mode))})
        self.poke()

    @property
    def session_budget_usd(self) -> float:
        return float(self.store.get_setting("session_budget_usd", self.config.get("limits.session_budget_usd", 0) or 0))

    def set_session_budget(self, usd: float) -> None:
        self.store.set_setting("session_budget_usd", max(0.0, float(usd)))

    def _limit(self, key: str) -> float:
        """A ``[limits]`` number, 0 when unset or not a number."""
        try:
            return max(0.0, float(self.config.get(f"limits.{key}") or 0))
        except (TypeError, ValueError):
            return 0.0

    def _usage(self, runs: list[dict[str, Any]]) -> dict[str, Any]:
        """``ledger.usage`` with the fallback charge for unknown-cost runs that had no allowance: the session cap."""
        return ledger.usage(runs, fallback_usd=self.session_budget_usd or None)

    def daily_usage(self) -> dict[str, Any]:
        """Today's use (local calendar day) of every budget dimension, over the runs started today."""
        midnight = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
        return self._usage(self.store.runs(limit=100_000, since=midnight))

    @staticmethod
    def _over(dim: str, used: float, cap: float, uncharged: int = 0) -> bool:
        if not cap:
            return False
        if dim == "usd":
            return uncharged > 0 or used >= cap - 1e-9
        return used >= cap

    def daily_status(self) -> dict[str, Any]:
        """The daily caps, today's usage against them, and the first one reached (as text) or None."""
        used = self.daily_usage()
        used["usd"] = self.store.spend_today() + used["unknown_usd"]    # the spend table, plus unknown costs charged
        caps = {"tasks": self._limit("daily_max_tasks"), "usd": self._limit("daily_budget_usd"),
                "minutes": self._limit("daily_max_minutes"), "turns": self._limit("daily_max_turns"),
                "tokens": self._limit("daily_max_tokens")}
        reached = None
        for dim in ("usd", "minutes", "turns", "tokens", "tasks"):
            if self._over(dim, used[dim], caps[dim], used["uncharged_runs"]):
                reached = _cap_text("daily", dim, used[dim], caps[dim], used["uncharged_runs"])
                break
        return {"caps": caps, "used": used, "reached": reached}

    def caps_status(self, mode: Mode | str) -> dict[str, Any]:
        mode = str(Mode(mode))
        caps = self.caps(mode)
        since = float(self.store.get_setting(f"caps_reset:{mode}", 0.0))
        used = self._usage(self.store.runs(limit=100_000, since=since, mode=mode))
        reached = None
        for dim in ("usd", "minutes", "turns", "tokens", "tasks"):
            if self._over(dim, used[dim], caps[f"max_{dim}"], used["uncharged_runs"]):
                reached = _cap_text(mode, dim, used[dim], caps[f"max_{dim}"], used["uncharged_runs"])
                break
        return {"mode": mode, **caps, "used_tasks": used["tasks"], "used_usd": used["usd"],
                "used_minutes": used["minutes"], "used_turns": used["turns"], "used_tokens": used["tokens"],
                "known_usd": used["known_usd"], "unknown_runs": used["unknown_runs"],
                "unknown_usd": used["unknown_usd"], "uncharged_runs": used["uncharged_runs"], "since": since,
                "reached": reached}

    def _window_task_ids(self, mode: str) -> set[str]:
        since = float(self.store.get_setting(f"caps_reset:{mode}", 0.0))
        return {r["task_id"] for r in self.store.runs(limit=100_000, since=since, mode=mode)}

    def _today_task_ids(self) -> set[str]:
        midnight = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
        return {r["task_id"] for r in self.store.runs(limit=100_000, since=midnight)}

    def task_usage(self, task: Task) -> dict[str, Any]:
        """Every budget dimension used by all of the task's runs (``usd`` charges unknown costs, see ledger.usage)."""
        return self._usage(self.store.runs(limit=100_000, task_id=task.id))

    def budget_for(self, task: Task) -> float | None:
        """The spending cap for the task's next run: the tightest of the session, task, mode and daily caps. A run
        with an unknown cost counts at the allowance it was given, never as $0 (T45)."""
        limits = []
        if self.session_budget_usd > 0:
            limits.append(self.session_budget_usd)
        task_cap = self._limit("task_budget_usd")
        if task_cap > 0:
            used = self.task_usage(task)
            limits.append(0.0 if used["uncharged_runs"] else task_cap - task.cost_usd - used["unknown_usd"])
        if self.mode != Mode.PAUSED:
            st = self.caps_status(self.mode)
            if st["max_usd"]:
                limits.append(0.0 if st["uncharged_runs"] else st["max_usd"] - st["used_usd"])
        daily = self._limit("daily_budget_usd")
        if daily > 0:
            used = self.daily_usage()
            limits.append(0.0 if used["uncharged_runs"] else daily - self.store.spend_today() - used["unknown_usd"])
        return max(0.0, min(limits)) if limits else None

    def allowance_for(self, task: Task) -> dict[str, tuple[float, str]]:
        """The non-dollar allowance of the task's next run (T45): for each of ``minutes``, ``turns`` and ``tokens``
        that some cap limits, ``(what is left, which cap: session|task|<mode>|daily)`` for the tightest one."""
        out: dict[str, tuple[float, str]] = {}

        def offer(dim: str, left: float, source: str) -> None:
            if dim not in out or left < out[dim][0]:
                out[dim] = (max(0.0, left), source)

        task_used = None
        daily_used = None
        mode = self.caps(self.mode) if self.mode != Mode.PAUSED else {}
        mode_used = None
        for dim in ("minutes", "turns", "tokens"):
            if cap := self._limit(f"session_max_{dim}"):
                offer(dim, cap, "session")
            if cap := self._limit(f"task_max_{dim}"):
                task_used = task_used or self.task_usage(task)
                offer(dim, cap - task_used[dim], "task")
            if cap := float(mode.get(f"max_{dim}") or 0):
                if mode_used is None:
                    since = float(self.store.get_setting(f"caps_reset:{self.mode}", 0.0))
                    mode_used = self._usage(self.store.runs(limit=100_000, since=since, mode=str(self.mode)))
                offer(dim, cap - mode_used[dim], str(self.mode))
            if cap := self._limit(f"daily_max_{dim}"):
                daily_used = daily_used or self.daily_usage()
                offer(dim, cap - daily_used[dim], "daily")
        return out

    def _allowance_hold(self, task: Task) -> dict[str, Any] | None:
        """Why the task's next run has no allowance left in some non-dollar dimension, or None."""
        for dim, (left, source) in self.allowance_for(task).items():
            if left < _MIN_ALLOWANCE[dim]:
                return sched_reason("budget_reached", f"no {_DIM_WORDS[dim]} left for its next session "
                                    f"({source} cap)", cap=f"{source}_{dim}", dimension=dim)
        return None

    # ==== models, effort and agents ============================================================
    def _task_title(self, task_id: str) -> str:
        t = self.store.task(task_id) if task_id else None
        return t.title if t else ""

    def agent_profile(self, task: Task) -> dict[str, Any]:
        if not task.agent:
            return {}
        prof = (self.config.get("agents") or {}).get(task.agent)
        if not isinstance(prof, dict):
            raise ValueError(f"unknown agent '{task.agent}' (define it under [agents.{task.agent}] in config.toml)")
        return dict(prof)

    def backend_for(self, task: Task) -> AgentBackend:
        """The task's agent backend: its ``agent:`` profile's, else the default one."""
        return self._agent_backend(task.agent)

    def _agent_backend(self, agent: str) -> AgentBackend:
        if not agent:
            return self.runner
        if agent not in self._backends:
            prof = (self.config.get("agents") or {}).get(agent)
            if not isinstance(prof, dict):
                raise ValueError(f"unknown agent '{agent}' (define it under [agents.{agent}] in config.toml)")
            self._backends[agent] = profile_backend(agent, dict(prof), self.config) or self.runner
        return self._backends[agent]

    def capabilities_for(self, task: Task | str) -> Capabilities | None:
        """The capabilities (T40) of a task's backend, or of an agent by name; None when the agent is unknown
        (starting it fails clearly)."""
        try:
            return self._agent_backend(task if isinstance(task, str) else task.agent).capabilities()
        except ValueError:
            return None

    def reviewer_backend(self) -> AgentBackend:
        """The backend that reviews diffs: ``gate.reviewer_agent`` (an ``[agents.<name>]`` profile or a backend
        name), else the default backend (T38 decision 4). Raises ValueError if it lacks the ``reviewer``
        capability."""
        return self._reviewing_backend("gate.reviewer_agent", str(self.config.get("gate.reviewer_agent") or ""))

    def critic_backend(self) -> AgentBackend:
        """The backend that critiques a planner's proposal (T22): ``plan.critique_agent``, else the reviewer agent
        (``gate.reviewer_agent``, else the default backend). It runs read-only, so it needs the ``reviewer``
        capability like a reviewer does (T38 decision 4); raises ValueError without it."""
        name = str(self.config.get("plan.critique_agent") or "").strip()
        if not name:
            return self._reviewing_backend("plan.critique_agent (via gate.reviewer_agent)",
                                           str(self.config.get("gate.reviewer_agent") or ""))
        return self._reviewing_backend("plan.critique_agent", name)

    def _reviewing_backend(self, setting: str, name: str) -> AgentBackend:
        name = name.strip()
        if not name or name == default_backend_name(self.config):
            backend = self.runner
        elif isinstance((self.config.get("agents") or {}).get(name), dict):
            backend = self._agent_backend(name)
        else:
            backend = self._backends.get(name) or make_backend(name, self.config)
            self._backends[name] = backend
        if not backend.capabilities().reviewer:
            raise ValueError(f"{setting}: agent '{name or default_backend_name(self.config)}' can't "
                             "review (it lacks the reviewer capability); pick another agent")
        return backend

    def model_for(self, task: Task) -> tuple[str, str]:
        """(model, effort) for the task's next session: the task's own, else its agent profile's, else the
        per-kind default, else the agent's fallback (``claude.model``, or nothing for a CLI agent, which runs its own
        default); then any tier escalation."""
        try:
            prof = self.agent_profile(task)
        except ValueError:
            prof = {}
        kind = str(task.kind)
        model = (task.model or str(prof.get("model") or "")
                 or str((self.config.get("models.kinds") or {}).get(kind) or "")
                 or fallback_model(task.agent or default_backend_name(self.config), self.config))
        effort = (task.effort or str(prof.get("effort") or "")
                  or str((self.config.get("models.efforts") or {}).get(kind) or ""))
        if task.tier:
            model = self.escalated(model, task.tier)
        return model, effort

    def escalated(self, model: str, steps: int) -> str:
        """The model `steps` tiers above `model` in models.tiers (unchanged if it isn't on the ladder)."""
        tiers = [str(x) for x in (self.config.get("models.tiers") or [])]
        base = model or str(self.config.get("models.assume") or "")
        low = base.lower()
        idx = next((i for i, tier in enumerate(tiers) if tier.lower() in low), None)
        if idx is None:
            return model
        return tiers[min(len(tiers) - 1, idx + steps)]

    def _maybe_escalate(self, t: Task) -> int:
        """After a failed fix attempt, move the task up one model tier. Returns the new tier."""
        if not self.config.get("models.escalate", True):
            return t.tier
        after = int(self.config.get("models.escalate_after_fix_attempts", 1) or 0)
        if not after or t.fix_attempts < after:
            return t.tier
        before, _ = self.model_for(t)
        trial = Task(**{**t.__dict__, "tier": t.tier + 1})
        after_model, _ = self.model_for(trial)
        if after_model == before:
            return t.tier
        self.store.emit("escalate", {"from": before or "(default)", "to": after_model, "tier": t.tier + 1},
                        task_id=t.id)
        return t.tier + 1

    # ==== acceptance evidence (T15) ============================================================
    def evidence_head(self, task_id: str) -> str:
        """The commit a task's evidence must match: its branch tip while the worktree exists, else the candidate
        the candidate its last landed merge operation validated. A done task always uses the landed candidate:
        ``_finish`` marks it done before it removes the worktree, and the branch tip need not be the candidate."""
        t = self.store.task(task_id)
        if self.git.worktree_exists(task_id) and (t is None or t.status != Status.DONE):
            return self.git.worktree_head(task_id)
        for op in reversed(self.store.merge_ops(task_id)):
            if op["kind"] != "rollback" and (op["landed_sha"] or op["pr_merge_sha"]):
                return op["validated_sha"] or op["landed_sha"]
        return self.git.worktree_head(task_id) if self.git.worktree_exists(task_id) else ""

    def acceptance_status(self, task_id: str) -> list[dict[str, Any]]:
        """Each acceptance check with its current or stale evidence (``evidence.status``)."""
        t = self.store.task(task_id)
        if t is None:
            raise ValueError(f"unknown task {task_id}")
        return evidence.status(self.store, t, self.evidence_head(task_id))

    # ==== write scopes =========================================================================
    def scope_always(self) -> list[str]:
        return scopes.normalise_patterns(self.config.get("scope.always", scopes.DEFAULT_ALWAYS) or [])

    def effective_scope(self, task: Task) -> list[str]:
        """The task's own scope, else its plan's default, plus one-off grants. Empty = anywhere."""
        base = task.scope
        if not base:
            plan = self.store.plan(task.plan_id)
            base = plan.scope if plan else []
        if not base:
            return []
        return [*base, *self.store.get_setting(f"scope_extra:{task.id}", [])]

    def widen_scope(self, task_id: str, patterns: list[str]) -> Task:
        """Add patterns to a task's own scope (copying the plan default first if it inherited one)."""
        t = self.store.task(task_id)
        if t is None:
            raise KeyError(task_id)
        add = scopes.normalise_patterns(patterns)
        if not add:
            raise ValueError("no patterns given")
        base = t.scope or (self.store.plan(t.plan_id).scope if self.store.plan(t.plan_id) else [])
        if not base:
            return t   # unrestricted already
        new = scopes.normalise_patterns([*base, *add])
        t = self.store.update_task(task_id, scope=new)
        self._commit_main([specs.write_task(self.repo, t)], f"workgang: widen write scope of {t.id}")
        self.store.emit("scope", {"scope": new, "added": add}, task_id=task_id)
        return t

    def scoped_gate_groups(self, files: list[str]) -> list[dict[str, Any]]:
        out = []
        for g in self.config.get("gate.scoped") or []:
            paths = scopes.normalise_patterns(g.get("paths") or [])
            if any(scopes.matches(f, p) for f in files for p in paths):
                out.append({"name": g.get("name") or ", ".join(paths), "commands": list(g.get("commands") or [])})
        return out

    def edit_plan(self, plan_id: str, **fields: Any) -> Plan:
        p = self.store.plan(plan_id)
        if p is None:
            raise KeyError(plan_id)
        if "scope" in fields:
            p.scope = scopes.normalise_patterns(fields["scope"])
        for k in ("title", "body", "priority"):
            if k in fields:
                setattr(p, k, fields[k])
        self.store.upsert_plan(p)
        self._commit_main([specs.write_plan(self.repo, p)], f"workgang: edit plan {p.id}")
        self.store.emit("plan", {"plan": p.to_dict()})
        self.poke()
        return p

    # ==== creation =============================================================================
    def create_goal(self, title: str, body: str = "", auto_plan: bool = True) -> Goal:
        g = Goal(self.store.next_id("G"), title, body)
        self.store.upsert_goal(g)
        files = [specs.write_goal(self.repo, g)]
        if auto_plan:
            p = Plan(self.store.next_id("P"), g.id, f"Plan for {g.id}: {title}", body)
            self.store.upsert_plan(p)
            files.append(specs.write_plan(self.repo, p))
            t = self._new_task(p.id, f"Plan: {title}", Kind.PLAN,
                               f"Break goal {g.id} ('{title}') into a DAG of tasks for plan {p.id}.\n\n{body}".strip())
            files.append(specs.write_task(self.repo, t))
        self._commit_main(files, f"workgang: add goal {g.id} {title}")
        self.poke()
        return g

    def create_plan(self, goal_id: str, title: str, body: str = "", with_planner: bool = True,
                    scope: list[str] | None = None) -> Plan:
        p = Plan(self.store.next_id("P"), goal_id, title, body, scope=scopes.normalise_patterns(scope))
        self.store.upsert_plan(p)
        files = [specs.write_plan(self.repo, p)]
        if with_planner:
            t = self._new_task(p.id, f"Plan: {title}", Kind.PLAN, f"Break plan {p.id} into tasks.\n\n{body}".strip())
            files.append(specs.write_task(self.repo, t))
        self._commit_main(files, f"workgang: add plan {p.id} {title}")
        self.poke()
        return p

    def _new_task(self, plan_id: str, title: str, kind: Kind | str, body: str = "",
                  depends_on: list[str] | None = None, estimate: float = 1.0, priority: int = 0,
                  status: Status = Status.BLOCKED, scope: list[str] | None = None, model: str = "",
                  effort: str = "", agent: str = "", deadline: Any = "", acceptance: Any = None,
                  produces: Any = None, consumes: Any = None, sizing: Any = None) -> Task:
        _check_model_fields({"effort": effort, "agent": agent}, self.config)
        self._check_effort(agent.strip(), effort.strip())
        deadline = specs.normalise_deadline(deadline)
        t = Task(id=self.store.next_id("T"), plan_id=plan_id, title=title, kind=Kind(kind), status=status,
                 body=body, depends_on=list(depends_on or []), estimate=estimate, priority=priority,
                 scope=scopes.normalise_patterns(scope), model=model.strip(), effort=effort.strip(),
                 agent=agent.strip(), deadline=deadline, acceptance=specs.normalise_acceptance(acceptance),
                 produces=contracts.normalise_produces(produces), consumes=contracts.normalise_consumes(consumes),
                 sizing=normalise_sizing(sizing))
        contracts.validate_task(t.produces, t.acceptance)
        dag.validate([*self.store.tasks(), t])
        return self.store.insert_task(t)

    def _check_effort(self, agent: str, effort: str) -> None:
        """Refuse an effort the task's backend doesn't accept (capability ``efforts``; T40)."""
        if not effort:
            return
        caps = self.capabilities_for(agent)
        if caps is not None and effort not in caps.efforts:
            who = f"agent '{agent or default_backend_name(self.config)}'"
            raise ValueError(f"{who} ignores effort" if not caps.efforts
                             else f"{who} accepts effort {', '.join(caps.efforts)}")

    def create_task(self, plan_id: str, title: str, kind: Kind | str, body: str = "",
                    depends_on: list[str] | None = None, estimate: float = 1.0, priority: int = 0,
                    scope: list[str] | None = None, model: str = "", effort: str = "", agent: str = "",
                    deadline: Any = "", acceptance: Any = None, produces: Any = None, consumes: Any = None,
                    sizing: Any = None) -> Task:
        if self.store.plan(plan_id) is None:
            raise ValueError(f"unknown plan {plan_id}")
        t = self._new_task(plan_id, title, kind, body, depends_on, estimate, priority, scope=scope, model=model,
                           effort=effort, agent=agent, deadline=deadline, acceptance=acceptance,
                           produces=produces, consumes=consumes, sizing=sizing)
        try:
            path = specs.write_task(self.repo, t)
        except OSError as e:
            # disk full, read-only, permissions: no task without its spec file (the next sync would drop it, or a
            # half-written file would be read back): take the row out again and say why (T10)
            self.store.db.execute("DELETE FROM tasks WHERE id=?", (t.id,))
            specs.task_path(self.repo, plan_id, t.id).unlink(missing_ok=True)
            self.store.emit("warning", {"text": f"could not add task '{title}': writing its spec file failed: {e}",
                                        "code": "spec_write_failed"})
            raise OSError(e.errno, f"could not write the spec file for {t.id} ({e.strerror or e}); nothing was "
                                   "added") from e
        self._commit_main([path], f"workgang: add task {t.id} {title}")
        self.poke()
        return t

    def edit_task(self, task_id: str, **fields: Any) -> Task:
        allowed = self._checked_edit(task_id, fields)
        t = self.store.update_task(task_id, **allowed)
        self._commit_main([specs.write_task(self.repo, t)], f"workgang: edit task {t.id}")
        if "acceptance" in allowed and t.status == Status.MERGING:   # a waiting merge may be unblocked (T16)
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                self._track(loop.create_task(self.merger.checks_resolved(task_id)))
        self.poke()
        return t

    EDIT_FIELDS = ("title", "body", "depends_on", "estimate", "priority", "kind", "scope", "model", "effort", "agent",
                   "deadline", "acceptance", "produces", "consumes", "sizing")

    def _checked_edit(self, task_id: str, fields: dict[str, Any],
                      graph_edits: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        """Validate and normalise an edit of a task's spec fields (unknown keys dropped) without applying it.
        ``graph_edits``: other edits to check the task graph with, made at the same time (task id -> fields)."""
        allowed = {k: v for k, v in fields.items() if k in self.EDIT_FIELDS}
        _check_model_fields(allowed, self.config)
        if str(allowed.get("effort") or "").strip() and (cur := self.store.task(task_id)) is not None:
            self._check_effort(str(allowed.get("agent", cur.agent) or "").strip(), str(allowed["effort"]).strip())
        if "produces" in allowed:
            allowed["produces"] = contracts.normalise_produces(allowed["produces"])
        if "consumes" in allowed:
            allowed["consumes"] = contracts.normalise_consumes(allowed["consumes"])
        if "acceptance" in allowed:
            allowed["acceptance"] = specs.normalise_acceptance(allowed["acceptance"])
        if "deadline" in allowed:
            allowed["deadline"] = specs.normalise_deadline(allowed["deadline"])
        if "scope" in allowed:
            allowed["scope"] = scopes.normalise_patterns(allowed["scope"])
        t = self.store.task(task_id)
        if t is None:
            raise KeyError(task_id)
        if "produces" in allowed or "acceptance" in allowed:
            contracts.validate_task(allowed.get("produces", t.produces), allowed.get("acceptance", t.acceptance))
        if "kind" in allowed:
            allowed["kind"] = Kind(str(allowed["kind"]))
        if "estimate" in allowed:
            allowed["estimate"] = float(allowed["estimate"])
        if "priority" in allowed:
            allowed["priority"] = int(allowed["priority"])
        if "depends_on" in allowed:
            allowed["depends_on"] = [str(d) for d in allowed["depends_on"] or []]
        if {"depends_on", "produces", "consumes"} & set(allowed):
            others = {k: v for k, v in (graph_edits or {}).items() if k != task_id}
            graph = {k: allowed[k] for k in ("depends_on", "produces", "consumes") if k in allowed}
            keys = ("depends_on", "produces", "consumes")
            trial = [Task(**{**x.__dict__, **graph}) if x.id == task_id else
                     Task(**{**x.__dict__, **{k: v for k, v in others[x.id].items() if k in keys}}) if x.id in others
                     else x for x in self.store.tasks()]
            dag.validate(trial)
        return allowed

    async def publish_contract(self, task_id: str, paths: list[str] | None = None,
                               actor: str = "agent") -> dict[str, Any]:
        """Land a task's produced contract files on main before the task finishes (decision T25)."""
        return await contracts.publish(self, task_id, paths, actor)

    # ==== scheduling ===========================================================================
    def poke(self) -> None:
        self.wake.set()

    def _on_store_event(self, type_: str, _payload: dict[str, Any]) -> None:
        if type_ in ("status", "task"):
            self._status_dirty = True

    def refresh(self) -> None:
        tasks = self.store.tasks()
        by_id = {t.id: t for t in tasks}
        self._on_main = contracts.on_main(self, tasks)   # T26: a consumed contract is ready once it is on main
        for t in tasks:
            if t.taken_over:
                continue
            ok = dag.deps_satisfied(t, by_id, self._on_main)
            if t.status == Status.BLOCKED and ok:
                self.store.set_status(t.id, Status.READY, actor="scheduler", reason="all dependencies are done"
                                      + ("; the contracts it consumes are ready" if t.consumes else ""))
            elif t.status == Status.READY and not ok:
                self.store.set_status(t.id, Status.BLOCKED, actor="scheduler",
                                      reason="a dependency is no longer done")
        for t in self.store.tasks():
            if t.status == Status.READY and t.kind == Kind.EXTERNAL:
                self.store.set_status(t.id, Status.WAITING_EXTERNAL, actor="scheduler",
                                      reason="external task is waiting for outside data")
                self.store.add_inbox(t.id, InboxType.EXTERNAL, {"title": t.title, "body": t.body})

    def candidates(self) -> list[Task]:
        return self._ranked()[0]

    def _ranked(self) -> tuple[list[Task], dict[str, tuple[Any, ...]], dict[str, int]]:
        """Ready candidates in start order, their rank keys (one component per RANK_RULES entry) and
        downstream counts. Order: human tasks first (attended), plan priority, task priority, overdue
        deadline (earliest first), critical path, downstream count, age."""
        mode = self.mode
        if mode == Mode.PAUSED:
            return [], {}, {}
        tasks = self.store.tasks()
        cp = dag.critical_path_lengths(tasks)
        down = dag.downstream_counts(tasks)
        now = time.time()
        plan_pri = {p.id: p.priority for p in self.store.plans()}
        ready = [t for t in tasks if t.status == Status.READY and t.id not in self.running and not t.taken_over
                 and t.kind != Kind.EXTERNAL]
        if mode == Mode.UNATTENDED:
            ready = [t for t in ready if t.kind in UNATTENDED_KINDS]
        attended = mode == Mode.ATTENDED

        def key(t: Task) -> tuple[Any, ...]:
            human = 1 if (attended and t.kind in HUMAN_KINDS) else 0
            due = specs.deadline_ts(t.deadline)
            overdue = (0, due) if due is not None and due <= now else (1, 0.0)
            return ((-human,), (-plan_pri.get(t.plan_id, 0),), (-t.priority,), overdue, (-cp.get(t.id, 0.0),),
                    (-down.get(t.id, 0),), (t.created_at, specs.numeric_suffix(t.id)))

        keys = {t.id: key(t) for t in ready}
        return sorted(ready, key=lambda t: keys[t.id]), keys, down

    def reserved_slots(self) -> int:
        """Slots ``limits.reserve_for_unblockers`` keeps for unblockers (true = 1); always leaves one general slot."""
        raw = self.config.get("limits.reserve_for_unblockers", False)
        try:
            n = int(raw or 0)
        except (TypeError, ValueError):
            n = 0
        return max(0, min(n, self.max_parallel - 1))

    def auth_problem(self) -> str | None:
        """Why the default agent can't start any session (its sign-in isn't set up), or None."""
        return setup_problem(default_backend_name(self.config), self.config)

    def _global_block(self) -> dict[str, Any] | None:
        """Why no task may start at all right now (ignoring free slots), as a scheduling reason."""
        if self.mode == Mode.PAUSED:
            return sched_reason("paused", "scheduling is paused")
        if problem := self.auth_problem():
            return sched_reason("auth", problem)
        failed = self.store.get_setting("auth_failed", None)
        if isinstance(failed, dict):   # T10: a session's sign-in was refused; the user renews it, then answers the inbox
            return sched_reason("auth", f"the agent's sign-in failed ({str(failed.get('message', ''))[:200]}); renew "
                                "it, then answer the inbox item", task=failed.get("task", ""))
        if time.time() < self.paused_until:
            return sched_reason("usage_limit", "usage limit: waiting until "
                                f"{time.strftime('%H:%M', time.localtime(self.paused_until))}", until=self.paused_until)
        # T45: a daily or mode cap on spending, wall-clock time, turns or tokens stops every new start. Task-count caps
        # don't: tasks already counted may still resume (see ``schedule``).
        day = self.daily_status()
        for dim in ("usd", "minutes", "turns", "tokens"):
            cap = day["caps"][dim]
            if self._over(dim, day["used"][dim], cap, day["used"]["uncharged_runs"]):
                text = (f"daily budget of ${cap:.2f} reached" if dim == "usd" and not day["used"]["uncharged_runs"]
                        else _cap_text("daily", dim, day["used"][dim], cap, day["used"]["uncharged_runs"]))
                return sched_reason("cap_reached", text, cap=f"daily_{dim}", limit=cap)
        st = self.caps_status(self.mode)
        for dim in ("usd", "minutes", "turns", "tokens"):
            cap = st[f"max_{dim}"]
            if self._over(dim, st[f"used_{dim}"], cap, st["uncharged_runs"]):
                return sched_reason("cap_reached", _cap_text(st["mode"], dim, st[f"used_{dim}"], cap,
                                                             st["uncharged_runs"]),
                                    cap=f"mode_{dim}", limit=cap, mode=st["mode"])
        if self.git.current_branch() != self.git.main:
            return sched_reason("not_on_main", f"primary checkout is not on {self.git.main}")
        return None

    def capacity_reason(self, running: int | None = None, block: dict[str, Any] | None | bool = True) -> str | None:
        """Why no new session can start at all, as text (``paused`` and ``at max parallel sessions`` are fixed)."""
        if block is True:
            block = self._global_block()
        if block:
            return "paused" if block["rule"] == "paused" else block["text"]
        if (len(self.running) if running is None else running) >= self.max_parallel:
            return "at max parallel sessions"
        return None

    def _status_reason(self, t: Task, by_id: dict[str, Task], inbox: dict[str, list[Any]]) -> dict[str, Any] | None:
        """The reason implied by a task's own state; None for a ready task the scheduler must weigh."""
        items = inbox.get(t.id, [])
        ids = [i.id for i in items]
        if t.status in TERMINAL:
            return sched_reason("finished", f"{t.status}")
        if t.taken_over:
            return sched_reason("taken_over", "taken over: the user is working on it in a terminal")
        if t.status == Status.DRAFT:
            return sched_reason("draft", "proposed by a planner; waiting for the plan review")
        if t.status == Status.BLOCKED:
            waiting = [d for d in t.depends_on if d not in by_id or by_id[d].status != Status.DONE]
            paths = contracts.waiting(t, by_id, self._on_main)
            prod = contracts.producers(by_id.values()) if paths else {}
            waiting += [d for p in paths for d in prod.get(p, []) if d not in waiting and d != t.id]
            if not waiting and not paths:
                return sched_reason("blocked_by", "dependencies are done; becomes ready on the next scheduler pass")
            statuses = {d: str(by_id[d].status) if d in by_id else "missing" for d in waiting}
            dead = dag.blocked_by_rejection(t, by_id, self._on_main)
            text = "blocked by " + ", ".join(f"{d} ({statuses[d].replace('_', ' ')})" for d in waiting
                                             if d in t.depends_on)
            if paths:   # T26: waiting for a contract file to reach main, not for its producer to finish
                text = (text + "; " if any(d in t.depends_on for d in waiting) else "waiting for ") + \
                    "contract " + ", ".join(f"{p} ({' / '.join(prod.get(p, [])) or 'no producer'}, not on main yet)"
                                            for p in paths)
                return sched_reason("blocked_by", text, tasks=waiting, statuses=statuses, rejected=dead,
                                    contracts=paths)
            if dead:
                text += "; re-plan or edit its dependencies"
            return sched_reason("blocked_by", text, tasks=waiting, statuses=statuses, rejected=dead)
        if t.status == Status.NEEDS_INPUT:
            kinds = sorted({str(i.type) for i in items})
            what = " and ".join(kinds) if kinds else "a response"
            return sched_reason("needs_human", f"waiting for your {what}", inbox=ids, types=kinds)
        if t.status == Status.WAITING_EXTERNAL or (t.status == Status.READY and t.kind == Kind.EXTERNAL):
            return sched_reason("waiting_external", "waiting for external data; resolve it by hand", inbox=ids)
        if t.status == Status.MERGING:
            checks = [i for i in items if i.type == InboxType.CHECK]
            if checks:   # T16: the gate passed; required human checks wait on a person
                ctl = [i for i in checks if i.payload.get("kind") == merge.CONTROL_KIND]
                names = ", ".join(str(i.payload.get("check_id", "")) for i in checks if i not in ctl)
                parts = ([f"confirm human check(s): {names}"] if names else []) + \
                    [f"approve changes to control files ({', '.join(i.payload.get('files') or [])})" for i in ctl]
                return sched_reason("needs_human", "waiting for you to " + " and ".join(parts),
                                    inbox=[i.id for i in checks], types=["check"])
            op = self.store.open_merge_op(t.id)
            if op is not None and op["state"] == str(merge.OpState.AWAITING_INTEGRATION):   # T19
                if op["held"]:
                    return sched_reason("needs_human", "waiting for your decision on a failed integration batch",
                                        inbox=ids, types=["error"])
                pos = self.integrator.position(t.id)
                return sched_reason("merging", f"waiting for integration (position {pos})", position=pos)
            return sched_reason("merging", "in the merge gate")
        if t.status == Status.PR_OPEN:
            return sched_reason("pr_open", f"waiting for pull request #{t.pr_number} to merge", pr=t.pr_number)
        if t.status == Status.ERROR:
            first = (t.error.strip().splitlines() or ["failed"])[0][:200]
            return sched_reason("error", f"failed: {first}; retry, restart or reject it", inbox=ids)
        return None

    def schedule(self, for_tick: bool = False) -> Schedule:
        """Decide which ready tasks start now and record why every other non-running task does not.

        ``tick`` starts exactly ``schedule().start``; views show ``reasons``. The order of the checks for a
        ready task is: mode, global blocks (paused, sign-in, usage limit, daily/mode caps, checkout),
        free slots, mode task cap, task budget, scope overlap. Candidates are weighed in ``candidates()`` order.
        Views also count tasks marked running by another process (``workgang status`` next to ``workgang run``);
        ``tick`` (``for_tick``) counts only this process's sessions, so a stale status can never wedge it.
        """
        sch = Schedule()
        tasks = self.store.tasks()
        by_id = {t.id: t for t in tasks}
        inbox: dict[str, list[Any]] = {}
        for item in self.store.inbox():
            inbox.setdefault(item.task_id, []).append(item)
        ready: list[Task] = []
        elsewhere = set() if for_tick else {t.id for t in tasks if t.status == Status.RUNNING}
        running = sch.running = sorted(set(self.running) | elsewhere)
        for t in tasks:
            if t.id in self.running or t.status == Status.RUNNING:
                continue
            r = self._status_reason(t, by_id, inbox)
            if r is None:
                ready.append(t)
            else:
                sch.reasons[t.id] = r
        mode = self.mode
        block = self._global_block()
        sch.capacity = self.capacity_reason(len(running), block)
        if mode == Mode.UNATTENDED:
            for t in ready:
                if t.kind not in UNATTENDED_KINDS:
                    sch.reasons[t.id] = sched_reason("mode_kind", f"unattended mode does not start {t.kind} tasks",
                                                     mode=str(mode), kind=str(t.kind))
        cands, keys, down = self._ranked()
        if mode == Mode.PAUSED:
            for t in ready:
                sch.reasons[t.id] = sched_reason("paused", "scheduling is paused")
            return sch
        avoid = bool(self.config.get("scope.avoid_overlap", True))
        busy: list[tuple[str, list[str]]] = [(i, self.effective_scope(by_id[i])) for i in running if i in by_id]
        max_tasks = self.caps(str(mode))["max_tasks"]
        counted = self._window_task_ids(str(mode)) if max_tasks else set()
        daily_tasks = int(self._limit("daily_max_tasks"))
        today = self._today_task_ids() if daily_tasks else set()
        def unblocker(t: Task) -> bool:
            return t.estimate <= UNBLOCKER_MAX_ESTIMATE and down.get(t.id, 0) > 0

        def hold(t: Task, pos: int) -> dict[str, Any] | None:
            """Why ``t`` may not start in a free slot (cap, budget, scope), or None."""
            if max_tasks and t.id not in counted and len(counted) >= max_tasks:
                return sched_reason(
                    "cap_reached", f"{mode} task cap reached ({len(counted)} of {max_tasks} tasks)",
                    cap="mode_tasks", limit=max_tasks, mode=str(mode), queue_position=pos)
            if daily_tasks and t.id not in today and len(today) >= daily_tasks:
                return sched_reason(
                    "cap_reached", _cap_text("daily", "tasks", len(today), daily_tasks),
                    cap="daily_tasks", limit=daily_tasks, queue_position=pos)
            if (at := self.retry_wait(t)) is not None:
                return sched_reason("retry_wait", "the connection dropped during its last session; retrying at "
                                    f"{time.strftime('%H:%M:%S', time.localtime(at))}", until=at, queue_position=pos)
            budget = self.budget_for(t)
            if budget is not None and budget < 0.01:
                return sched_reason("budget_reached", "no spending budget left for its next session",
                                    budget_usd=budget, queue_position=pos)
            if (short := self._allowance_hold(t)) is not None:
                return {**short, "detail": {**short["detail"], "queue_position": pos}}
            caps = self.capabilities_for(t)
            if mode == Mode.UNATTENDED and budget is not None and caps is not None and not caps.reports_cost:
                agent = t.agent or default_backend_name(self.config)
                return sched_reason(   # T38 decision 3: spending no cap can see
                    "backend_unsupported", f"agent '{agent}' reports no cost and a dollar cap is set; unattended "
                    "mode doesn't start it (remove the cap or run it attended)", capability="usage.cost",
                    agent=agent, queue_position=pos)
            mine = self.effective_scope(t)
            clash = [i for i, other in busy if mine and other and scopes.overlap(mine, other)] if avoid else []
            if clash:
                return sched_reason("scope_overlap", f"write scope overlaps {', '.join(clash)}",
                                    tasks=clash, queue_position=pos)
            return None

        # slots still kept for unblockers: the reserve, less the unblockers already running
        need = self.reserved_slots()
        if need:
            need -= sum(1 for i in running if i in by_id and unblocker(by_id[i]))
        held_for_reserve = False
        reserved_starts: set[str] = set()
        for pos, t in enumerate(cands, 1):
            if block:
                sch.reasons[t.id] = {**block, "detail": {**block["detail"], "queue_position": pos}}
                continue
            used = len(running) + len(sch.start)
            if used >= self.max_parallel:
                sch.reasons[t.id] = sched_reason(
                    "concurrency_limit", f"all {self.max_parallel} session slots are busy (#{pos} in the queue)",
                    tasks=[*running, *sch.start], limit=self.max_parallel, queue_position=pos)
                continue
            if need > 0 and self.max_parallel - used <= need and not unblocker(t):
                waiting = [u.id for u in cands[pos:] if unblocker(u) and hold(u, pos) is None][:need]
                if waiting:
                    held_for_reserve = True
                    sch.reasons[t.id] = sched_reason(
                        "reserved_slot", "the free slot is reserved for a short task that unblocks others "
                        f"({', '.join(waiting)}; limits.reserve_for_unblockers)",
                        tasks=waiting, reserved=self.reserved_slots(), queue_position=pos)
                    continue
            if (r := hold(t, pos)) is not None:
                sch.reasons[t.id] = r
                continue
            sch.start.append(t.id)
            busy.append((t.id, self.effective_scope(t)))
            counted.add(t.id)
            if unblocker(t):
                need -= 1
            if held_for_reserve:
                reserved_starts.add(t.id)
                sch.reasons[t.id] = sched_reason(
                    "starting", "starts on the next scheduler pass, in the slot reserved for unblockers "
                    f"({down.get(t.id, 0)} unfinished tasks wait on it)", queue_position=pos, reserved=True,
                    unblocks=down.get(t.id, 0))
            else:
                sch.reasons[t.id] = sched_reason("starting", "starts on the next scheduler pass",
                                                 queue_position=pos)
        self._explain_ranking(sch, keys, reserved_starts)
        return sch

    @staticmethod
    def _explain_ranking(sch: Schedule, keys: dict[str, tuple[Any, ...]], reserved: set[str]) -> None:
        """Name the ranking rule that decided who got the slots: each ranked starter versus the first task
        left waiting for a slot, and each task waiting for a slot versus the last ranked starter."""
        waiting = [i for i in keys if sch.reasons.get(i, {}).get("rule") in ("concurrency_limit", "reserved_slot")]
        waiting.sort(key=lambda i: keys[i])
        ranked = [i for i in sch.start if i not in reserved]
        if waiting:
            first = waiting[0]
            for i in ranked:
                rule = deciding_rule(keys[i], keys[first])
                r = sch.reasons[i]
                r["text"] += f"; ahead of {first}: {RANK_RULES[rule]}"
                r["detail"].update(ranked_by=rule, ranked_against=first)
        if ranked:
            last = ranked[-1]
            for i in waiting:
                r = sch.reasons[i]
                if r["rule"] != "concurrency_limit":
                    continue
                rule = deciding_rule(keys[last], keys[i])
                r["text"] += f"; {last} goes first: {RANK_RULES[rule]}"
                r["detail"].update(ranked_by=rule, ranked_against=last)

    def schedule_reason(self, task_id: str) -> dict[str, Any] | None:
        return self.schedule().reasons.get(task_id)

    # ==== inbox triage =========================================================================
    def urgent_threshold(self) -> int:
        """``notify.urgent_downstream``: an open item is urgent when this many other tasks wait on it (0 = never)."""
        try:
            return max(0, int(self.config.get("notify.urgent_downstream", URGENT_DOWNSTREAM_DEFAULT) or 0))
        except (TypeError, ValueError):
            return URGENT_DOWNSTREAM_DEFAULT

    def inbox_triage(self, sch: Schedule | None = None) -> dict[int, dict[str, Any]]:
        """Per open inbox item: the tasks it blocks, the work held up behind them, its links and likely duplicates.

        ``blocks``: the unfinished tasks waiting on the item itself (its own task, plus any task whose
        scheduling reason names it). ``downstream``: tasks held up by those, directly or transitively
        (``Schedule.waiting_on``). ``held_tasks``/``held_estimate``: how many tasks and how much estimate
        that is, blocks included. ``urgent``: ``downstream`` reaches ``notify.urgent_downstream``.
        ``links``: the other items in its link group (``link_group`` is the group id, 0 = unlinked).
        ``suggested_links``: open items that look like duplicates; only a suggestion, nothing is linked.
        """
        items = self.store.inbox()
        if not items:
            return {}
        sch = sch or self.schedule()
        by_id = {t.id: t for t in self.store.tasks()}
        named: dict[int, set[str]] = {}
        for tid, r in sch.reasons.items():
            for iid in r.get("inbox") or []:
                named.setdefault(iid, set()).add(tid)
        groups = self.store.inbox_link_groups()
        members: dict[int, list[int]] = {}
        for iid, g in groups.items():
            members.setdefault(g, []).append(iid)
        words = {i.id: _item_words(i) for i in items}
        threshold = self.urgent_threshold()
        out: dict[int, dict[str, Any]] = {}
        for it in items:
            blocks = sorted(tid for tid in {it.task_id} | named.get(it.id, set())
                            if tid in by_id and by_id[tid].status not in TERMINAL)
            down: set[str] = set()
            for tid in blocks:
                down.update(sch.waiting_on(tid))
            downstream = sorted(down - set(blocks), key=lambda t: (specs.numeric_suffix(t), t))
            held = [*blocks, *downstream]
            group = groups.get(it.id, 0)
            links = sorted(i for i in members.get(group, []) if i != it.id) if group else []
            mine = words[it.id]
            suggested = []
            for other in items:
                if other.id == it.id or other.type != it.type or (group and groups.get(other.id) == group):
                    continue
                theirs = words[other.id]
                if mine and theirs and len(mine & theirs) / len(mine | theirs) >= DUPLICATE_SIMILARITY:
                    suggested.append(other.id)
            out[it.id] = {
                "item": it.id, "blocks": blocks, "downstream": downstream, "held_tasks": len(held),
                "held_estimate": round(sum(by_id[t].estimate for t in held), 2),
                "urgent": bool(threshold) and len(downstream) >= threshold,
                "escalated_at": it.payload.get("escalated_at"),
                "link_group": group, "links": links, "suggested_links": suggested[:5],
            }
        return out

    def link_inbox(self, item_ids: list[int]) -> list[int]:
        """Link related or duplicate inbox items (the user's explicit choice). Returns the whole group."""
        return self.store.link_inbox(item_ids)

    def unlink_inbox(self, item_id: int) -> list[int]:
        return self.store.unlink_inbox(item_id)

    def _escalate_urgent(self, sch: Schedule) -> list[int]:
        """Escalate each urgent blocker once: mark it (``payload.escalated_at``, which survives restarts),
        emit ``inbox_escalated`` and send one notification. An item linked to one already escalated is not
        escalated again. Returns the items escalated now."""
        if not self.urgent_threshold():
            return []
        triage = self.inbox_triage(sch)
        fresh = [tr for tr in triage.values() if tr["urgent"] and not tr["escalated_at"]]
        if not fresh:
            return []
        groups = self.store.inbox_link_groups()
        done_groups = {groups[i.id] for i in self.store.inbox(open_only=False)
                       if i.id in groups and i.payload.get("escalated_at")}
        out: list[int] = []
        for tr in sorted(fresh, key=lambda tr: (-len(tr["downstream"]), tr["item"])):
            if tr["link_group"] and tr["link_group"] in done_groups:
                continue
            item = self.store.update_inbox_payload(tr["item"], escalated_at=time.time())
            if tr["link_group"]:
                done_groups.add(tr["link_group"])
            held = [*tr["blocks"], *tr["downstream"]]
            self.store.emit("inbox_escalated", {"item": item.id, "blocks": tr["blocks"],
                                                "downstream": tr["downstream"], "held_estimate": tr["held_estimate"]},
                            task_id=item.task_id)
            self.notifier.escalate(str(item.type), item.task_id, item.payload, tr["downstream"] or held,
                                   item_id=item.id)
            out.append(item.id)
        return out

    async def tick(self) -> list[str]:
        self._aloop = asyncio.get_running_loop()
        self.refresh()
        if self._reclaim:
            self._reclaim_runs()
        if self.store.get_setting("specs_unwritten", []):
            await self._write_pending_specs()
        resume, self._resume = self._resume, []
        for item in resume:   # merges that recover() reconciled: carry them on before anything new starts
            self._track(asyncio.create_task(self.merger.resume(item), name=f"merge-resume-{item[1]}"))
        self.integrator.kick()   # T19: tasks waiting for an integration candidate (also after a restart)
        try:
            await self.poll_prs()
        except Exception:
            log.exception("polling pull requests failed")
        started: list[str] = []
        sch = self.schedule(for_tick=True)
        try:
            self._escalate_urgent(sch)
        except Exception:  # triage must never stop scheduling
            log.exception("escalating urgent inbox items failed")
        for tid in sch.start:
            if self.capacity_reason():
                break
            await self.start(tid)
            started.append(tid)
        if self._status_dirty:
            self._status_dirty = False
            try:
                (self.fdir / "STATUS.md").write_text(ctxmod.render_status(self.store), encoding="utf-8", newline="\n")
            except OSError:
                pass
        return started

    HOUSEKEEPING_EVERY = 86400.0

    def housekeeping(self, *, force: bool = False, take_backup: bool = True) -> dict[str, Any] | None:
        """T101: the automatic backup, backup rotation and [retention] pruning, at most once a day (``force``: now).
        Runs only while nothing is running, so pruning's VACUUM never waits on a session. Logs one ``retention``
        event with counts. Never raises: housekeeping must not stop the scheduler."""
        from . import datacmd
        now = time.time()
        if self.running or self.inflight:
            return None
        try:
            last = float(self.store.get_setting("housekeeping:last", 0) or 0)
            if not force and now - last < self.HOUSEKEEPING_EVERY:
                return None
            self.store.set_setting("housekeeping:last", now)
        except Exception:  # noqa: BLE001 - a locked database: not marked done, so the next tick tries again
            log.exception("housekeeping could not read its schedule")
            return None
        try:
            out = datacmd.housekeeping(self.repo, self.config, now=now, take_backup=take_backup)
            self.store.emit("retention", datacmd.summary(out), reason="housekeeping")
        except Exception as e:  # noqa: BLE001 - a locked database or a full disk: try again tomorrow
            log.exception("housekeeping failed")
            try:
                self.store.emit("retention", {"error": str(e)}, reason="housekeeping")
            except Exception:  # noqa: BLE001
                pass
            return None
        return out

    async def loop(self, interval: float = 2.0) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # never let the scheduler die
                log.exception("tick failed")
            try:
                self.housekeeping()   # at `serve` start (the first idle tick) and then daily
            except Exception:  # a locked database: try again on the next tick
                log.exception("housekeeping failed")
            # asyncio.timeout, not wait_for: on Python 3.11, wait_for can swallow a cancel that arrives as the wake
            # event fires, so `loop` never stopped and whoever awaited it after cancelling hung (seen in CI)
            try:
                async with asyncio.timeout(interval):
                    await self.wake.wait()
            except TimeoutError:
                pass
            self.wake.clear()

    def start_background(self) -> None:
        self._loop_task = asyncio.create_task(self.loop())

    async def shutdown(self) -> None:
        if self._loop_task:
            self._loop_task.cancel()
        for task in list(self.running.values()):
            task.cancel()
        await asyncio.gather(*self.running.values(), return_exceptions=True)

    async def wait_idle(self, timeout: float = 30) -> None:
        """Tick until nothing is running and nothing new starts (tests / CLI `run --once`)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            started = await self.tick()
            if self.running or self.inflight:
                await asyncio.gather(*list(self.running.values()), *list(self.inflight), return_exceptions=True)
                continue
            if not started:
                return
        raise TimeoutError("engine did not become idle")

    # ==== running a session ====================================================================
    def handoff_reason(self, t: Task) -> str | None:
        """Why the task's next run should start a fresh session from a handoff summary, if it should."""
        if not t.session_id or not t.pending_message:
            return None
        after = int(self.config.get("context.handoff_after_fix_attempts", 2) or 0)
        last = int(self.store.get_setting(f"handoff_fix:{t.id}", 0))
        if after and t.fix_attempts >= after and t.fix_attempts > last:
            return f"fix attempt {t.fix_attempts}"
        limit = int(self.config.get("context.handoff_context_tokens", 0) or 0)
        caps = self.capabilities_for(t)
        if limit and t.context_tokens >= limit and (caps is None or "context" in caps.usage):
            return f"context reached {t.context_tokens:,} tokens"
        return None

    async def start(self, task_id: str) -> None:
        t = self.store.task(task_id)
        assert t is not None
        pending = t.pending_message
        queued = self.store.get_setting(f"mail:{t.id}", [])
        if queued:   # messages that reached the session too late in its last run
            self.store.set_setting(f"mail:{t.id}", [])
            pending = "\n\n".join([*([pending] if pending else []), *queued])
        reason = self.handoff_reason(t)
        for it in self.store.inbox(task_id=t.id):   # T10: a usage limit's note is answered by the task starting again
            if it.payload.get("kind") in ("rate_limit", "auth"):
                self.store.resolve_inbox(it.id, {"closed": "the task started again"})
        self.store.set_status(t.id, Status.RUNNING, pending_message="", error="", actor="scheduler",
                              reason="started a session" + (f" (handoff: {reason})" if reason else ""))
        try:
            await self._launch(t, pending, reason)
        except sqlite3.Error as e:
            # the database refused a write between "running" and the session's start: don't leave the task marked
            # running with nothing behind it; tick puts it back once the database takes writes (T10)
            if t.id not in self.running:
                self._reclaim[t.id] = f"{type(e).__name__}: {e}"
            raise

    async def _launch(self, t: Task, pending: str, reason: str | None) -> None:
        """The rest of ``start``, once the task is marked running: worktree, contracts, then the session task."""
        try:
            backend = self.backend_for(t)
            cwd, lost = await asyncio.to_thread(self._worktree_for, t)
            await asyncio.to_thread(self.git.worktree_git, cwd)   # C1: never start on a redirected .git file
            if lost:
                pending = "\n\n".join([lost, *([pending] if pending else [])])
            if t.consumes:   # T26: record which version of each consumed contract this run builds on
                await asyncio.to_thread(contracts.pin, self, t)
        except sqlite3.Error:
            raise
        except Exception as e:
            if _DISK_FULL.search(str(e)):   # T91: not the task's fault; it goes back to ready once there is room
                log.warning("could not create %s's worktree: the disk is full", t.id)
                self._reclaim[t.id] = f"could not create the worktree, the disk is full: {str(e)[:500]}"
                self.warnings.append(f"{t.id}: could not create its worktree (disk full); it is retried later")
                return
            self._fail(t.id, f"could not start: {e}" if isinstance(e, ValueError) else f"could not create worktree: {e}",
                       actor="system" if isinstance(e, ValueError) else "git")
            return
        caps = backend.capabilities()
        can_resume = caps.resume
        self._warn_unknown_cost(t, caps)
        if reason and can_resume:
            self.running[t.id] = self._track(asyncio.create_task(
                self._guarded(t.id, self._handoff_then_run(t.id, cwd, pending, reason)), name=f"handoff-{t.id}"))
            return
        resumes = bool(t.session_id) and can_resume
        if pending and not resumes:   # nothing to resume: a full briefing, then what happened
            message = ctxmod.build_prompt(self.repo, self.store, t, self.config, now=pending)
        else:
            message = pending or ctxmod.build_prompt(self.repo, self.store, t, self.config)
        model, effort = self.model_for(t)
        self.store.emit("run_start", {"message": message[:4000], "resume": resumes, "model": model,
                                      "effort": effort, "agent": t.agent}, task_id=t.id)
        self.running[t.id] = self._track(asyncio.create_task(
            self._guarded(t.id, self._run(t.id, cwd, message, pending=pending)), name=f"run-{t.id}"))

    async def _guarded(self, task_id: str, coro: Any) -> None:
        """Run a task's session coroutine. A storage failure (the database busy past its retries, locked, or full; a
        failed write) while recording the run must not leave the task marked running with nothing behind it until
        the next restart: the task is remembered and ``tick`` puts it back to ready once the database takes writes
        again (``_reclaim_runs``; T10)."""
        try:
            await coro
        except (sqlite3.Error, OSError) as e:
            log.exception("recording the run of %s failed", task_id)
            self.running.pop(task_id, None)
            self.sessions.pop(task_id, None)
            self._reclaim[task_id] = f"{type(e).__name__}: {e}"
            self.warnings.append(f"could not record the end of {task_id}'s session ({e}); it is retried when the "
                                 "database takes writes again")

    def _reclaim_runs(self) -> None:
        """Put back to ready the tasks whose run ended while their result couldn't be recorded (``_guarded``): their
        open runs are closed, the history says what happened, and the session resumes with a note. Tasks the database
        still refuses stay for the next tick."""
        for task_id, error in list(self._reclaim.items()):
            try:
                t = self.store.task(task_id)
                if t is None or t.status != Status.RUNNING or task_id in self.running:
                    self._reclaim.pop(task_id, None)
                    continue
                with self.store.transaction():
                    for r in self.store.runs(task_id=task_id):
                        if r["ended_at"] is None:
                            self.store.end_run(r["id"], result="storage_error")
                    self.store.emit("reconcile", {"code": "storage_error", "error": error[:2000]}, task_id=task_id,
                                    actor="system", reason=f"could not record the end of the session: {error}")
                    msg = ("Workgang could not record the end of your last run (a storage error: "
                           f"{error[:300]}). Check the worktree state and continue the task; if it was finished, "
                           "call complete_task again.")
                    self.store.set_status(task_id, Status.READY, pending_message=msg if t.session_id else "",
                                          actor="system", code="storage_error",
                                          reason="the end of the session could not be recorded (storage error)")
                self._reclaim.pop(task_id, None)
            except (sqlite3.Error, OSError):
                log.warning("database still refuses writes; %s stays marked running for now", task_id)
                return

    def _worktree_for(self, t: Task) -> tuple[Path, str]:
        """The task's worktree, created if need be. A task that has run before (a session, or its branch) whose
        worktree is gone was cleaned up by hand: it is recreated from the branch (or main, if that went too), the
        event history says so, and the second value is a note for the session (T9)."""
        if self.git.worktree_exists(t.id):
            return self.git.worktree_path(t.id), ""
        had_branch = self.git.has_branch(t.id)
        cwd = self.git.create_worktree(t.id)
        if not (t.session_id or had_branch):
            return cwd, ""     # a first run
        head = self.git.worktree_head(t.id)
        base = f"its branch {self.git.branch(t.id)}" if had_branch else f"{self.git.main} (its branch was gone too)"
        self.store.emit("reconcile", {"code": "worktree_recreated", "branch_kept": had_branch, "head": head},
                        task_id=t.id, actor="system",
                        reason=f"the worktree of {t.id} was missing; recreated from {base} at {head[:12]}")
        return cwd, (f"Your worktree was missing (deleted outside Workgang) and has been recreated from {base} at "
                     f"commit {head[:12]}. Uncommitted changes from earlier runs are gone"
                     + ("" if had_branch else ", and so are earlier commits") +
                     ". Check the worktree and git log before you continue.")

    def _warn_unknown_cost(self, t: Task, caps: Capabilities) -> None:
        """T38 decision 3, attended side: say once per agent that dollar caps can't see what it spends."""
        if caps.reports_cost or self.budget_for(t) is None:
            return
        agent = t.agent or default_backend_name(self.config)
        key = f"unknown_cost_warned:{agent}"
        if self.store.get_setting(key, False):
            return
        self.store.set_setting(key, True)
        self.store.emit("warning", {"text": f"agent '{agent}' reports no cost: its runs are recorded as unknown "
                                            "spending, dollar caps can't stop them mid-run, and each run counts "
                                            "against the dollar caps at its whole allowance", "agent": agent},
                        task_id=t.id)

    def _track(self, task: asyncio.Task[Any]) -> asyncio.Task[Any]:
        self.inflight.add(task)
        task.add_done_callback(self.inflight.discard)
        return task

    async def _handoff_then_run(self, task_id: str, cwd: Path, pending: str, reason: str) -> None:
        """Summarise the old session, then continue the task in a fresh one."""
        t = self.store.task(task_id)
        assert t is not None
        self.store.emit("handoff", {"state": "start", "reason": reason, "old_session": t.session_id,
                                    "context_tokens": t.context_tokens}, task_id=task_id)
        summary = ""
        backend = self.backend_for(t)
        if backend.capabilities().handoff_summaries:   # T40: else no summary run, straight to the git log below
            spec = self._spec(t, cwd, "", role="handoff")
            run_id = self.store.start_run(task_id, t.session_id, str(self.mode), "handoff", spec.budget_usd,
                                          handoff=True)
            spec.run_id = run_id
            try:
                got = await backend.summarise(t.session_id or "", spec)
                summary, cost = got.text.strip(), float(got.cost_usd or 0.0)
                self.store.add_spend(task_id, cost)
                self.store.end_run(run_id, cost_usd=got.cost_usd, reported_usd=got.cost_usd, result="handoff",
                                   cost_source="unavailable" if got.cost_usd is None else "reported")
            except asyncio.CancelledError:
                self.store.end_run(run_id, result="cancelled")
                self.running.pop(task_id, None)
                raise
            except Exception as e:
                summary = ""
                self.store.end_run(run_id, result="error")
                self.store.emit("warning", {"text": f"handoff summary failed: {e}"}, task_id=task_id)
        if not summary:
            log_ = await asyncio.to_thread(self.git.run, "log", "--oneline", f"{self.git.main}..HEAD", cwd=cwd, check=False)
            summary = ("The previous session couldn't write a handoff. Its commits on this branch:\n\n"
                       f"```\n{log_.stdout.strip() or '(none)'}\n```\nInspect the worktree and git log before continuing.")
        self.store.set_setting(f"handoff_fix:{task_id}", t.fix_attempts)
        t = self.store.update_task(task_id, session_id=None, context_tokens=0, handoffs=t.handoffs + 1)
        message = ctxmod.build_prompt(self.repo, self.store, t, self.config, handoff=summary, now=pending)
        self.store.emit("handoff", {"state": "done", "summary": summary[:6000]}, task_id=task_id)
        self.store.emit("run_start", {"message": message[:4000], "resume": False, "handoff": True}, task_id=task_id)
        await self._run(task_id, cwd, message)

    def _spec(self, task: Task, cwd: Path, message: str, role: str = "task") -> SessionSpec:
        """Everything the engine decides about one backend run (``SessionSpec``)."""
        model, effort = self.model_for(task)
        if role == "reviewer":
            model = str(self.config.get("gate.reviewer_model") or "") or model
        caps = self.capabilities_for(task)
        if caps is not None:      # T40: never pass a backend a value it can't use
            model = model if caps.model_selection else ""
            effort = effort if effort in caps.efforts else ""
        security = profiles.for_task(self.config, task).as_dict()
        # C1: the worktree and git directories as Workgang created them, for backends that need them (the sandbox's
        # mounts, the briefing's exclude entry), so none of them asks git inside the session-writable worktree
        try:
            record = self.git.worktree_record(cwd)
        except GitError as e:
            record = {"refused": str(e)}
        if record is not None:
            security["git"] = record
        return SessionSpec(task_id=task.id, cwd=cwd, message=message, role=role, model=model, effort=effort,
                           budget_usd=self.budget_for(task), write_scope=self.effective_scope(task),
                           scope_always=self.scope_always(), allow=self.allow_for(task),
                           timeouts=Timeouts.from_config(self.config), task=task, security=security)

    def _host(self, task: Task, spec: SessionSpec) -> BridgeHost:
        """The engine side of a run (``Host``): Workgang's permission decision with the user's grants (T31), the
        live-question window, and the Workgang verbs, recorded in a ``Bridge`` that the outcome logic reads."""
        task_id = task.id
        bridge = Bridge(validate_proposal=self._validator(task))
        bridge.on_note = lambda kind, text: self.share_note(task_id, kind, text)

        async def ask_live(questions: list[dict[str, Any]], context: str, source: str) -> dict[str, Any] | None:
            return await self._ask_live(task_id, bridge, questions, context, source)

        def check(tool: str, args: dict[str, Any]) -> tuple[bool, str]:
            return self.authorize(task_id, tool, args, cwd=spec.cwd, allow=spec.allow, write_scope=spec.write_scope,
                                  always=spec.scope_always)

        caps = self.capabilities_for(task)
        return BridgeHost(bridge, check=check, cwd=spec.cwd, ask=ask_live, role=spec.role,
                          live=caps is None or caps.live_questions)

    async def _drive(self, task_id: str, session: Session, spec: SessionSpec, *, track_session: bool = True,
                     limiter: "SessionLimiter | None" = None):
        """Run a session to its terminal event under the engine's watchdog, recording every event (T38
        decision 2: ``actor = backend``, with the session and run ids). A ``limiter`` (T45) sees every event and
        stops the session when it uses up its wall-clock, turn or token allowance."""
        def on_event(ev: SessionEvent) -> None:
            if ev.event == "started" and ev.payload.get("ref") and track_session:
                self.store.update_task(task_id, session_id=str(ev.payload["ref"]))
            typ, data = record(ev)
            self.store.emit(typ, data, task_id=task_id, actor="backend", session_id=session.ref or "",
                            run_id=spec.run_id)
            if limiter is not None and (hit := limiter.observe(ev)) is not None and not ev.terminal:
                self._stop_for_cap(task_id, session, spec, hit)

        if limiter is None or "minutes" not in limiter.allowance:
            return await drive(session, spec.timeouts, on_event)
        seconds = limiter.allowance["minutes"][0] * 60

        def out_of_time() -> None:
            if (hit := limiter.timed_out()) is not None:
                self._stop_for_cap(task_id, session, spec, hit)

        timer = asyncio.get_running_loop().call_later(max(0.0, seconds), out_of_time)
        try:
            return await drive(session, spec.timeouts, on_event)
        finally:
            timer.cancel()

    def _end_run_with_usage(self, run_id: int, task_id: str, session: Session | None, limiter: SessionLimiter,
                            **fields: Any) -> None:
        """End a run that stopped without a result (cancelled), keeping what the session had used so far: its cost
        (charged to the task) and tokens, so that caps see it (T45). With no session, nothing is known."""
        if session is not None:
            try:
                res = to_result(SessionEvent("interrupted", {"reason": "stopped"}), session.usage(), session.ref)
            except Exception:  # noqa: BLE001 - usage is best effort here; the run still ends
                res = None
            if res is not None:
                fields.update(res.ledger())
                fields["turns"] = max(res.turns, limiter.turns)
                self.store.add_spend(task_id, res.cost_usd, res.cost_source)
        self.store.end_run(run_id, **fields)

    def _stop_for_cap(self, task_id: str, session: Session, spec: SessionSpec, hit: dict[str, Any]) -> None:
        """Interrupt a session that used up an allowance (T45); ``_handle_result`` parks the task once it ends."""
        self.store.emit("cap_reached", hit, task_id=task_id, actor="system", run_id=spec.run_id)
        self._track(asyncio.ensure_future(session.interrupt(hit["text"], by="watchdog")))

    def _record_end(self, task_id: str, spec: SessionSpec, session: Session | None, event: str,
                    **payload: Any) -> None:
        """A terminal event the session couldn't send itself (cancelled, crashed)."""
        typ, data = record(SessionEvent(event, payload))
        self.store.emit(typ, data, task_id=task_id, actor="backend",
                        session_id=(session.ref if session is not None else "") or "", run_id=spec.run_id)

    # ==== messages to running sessions, shared notes ==========================================
    def _stash_mail(self, task_id: str, session: Session | None) -> None:
        """Keep messages a run didn't get to; they go with the task's next run."""
        if session is None:
            return
        if self.sessions.get(task_id) is session:
            self.sessions.pop(task_id, None)
        left = session.pending_messages()
        if left:
            key = f"mail:{task_id}"
            self.store.set_setting(key, [*self.store.get_setting(key, []), *left])
            self.store.emit("mail_queued", {"count": len(left)}, task_id=task_id)

    def send_message(self, task_id: str, text: str, sender: str = "the user") -> str:
        """Message a task's session. A running session gets it at its next tool call; any other task gets it
        when its session next runs. Returns "live" or "queued"."""
        text = text.strip()
        if not text:
            raise ValueError("empty message")
        t = self.store.task(task_id)
        if t is None:
            raise KeyError(task_id)
        if t.status in TERMINAL:
            raise ValueError(f"{task_id} is {t.status}")
        wrapped = f"Message from {sender}, sent while you were working:\n\n{text}"
        self.store.emit("user_message", {"text": text, "from": sender}, task_id=task_id)
        sess = self.sessions.get(task_id)
        if sess is not None and t.status == Status.RUNNING and sess.send_message(wrapped) == "live":
            return "live"
        key = f"mail:{task_id}"
        self.store.set_setting(key, [*self.store.get_setting(key, []), wrapped])
        return "queued"

    def broadcast(self, text: str, task_ids: list[str] | None = None) -> dict[str, str]:
        """Message every running session (or the ones named)."""
        targets = task_ids or sorted(i for i, b in self.sessions.items()
                                     if (t := self.store.task(i)) and t.status == Status.RUNNING)
        return {tid: self.send_message(tid, text) for tid in targets}

    def share_note(self, task_id: str, kind: str, text: str) -> str:
        t = self.store.task(task_id)
        if t is None:
            return "Unknown task."
        self.store.add_note(task_id, t.plan_id, kind, text)
        deliver = str(self.config.get("notes.deliver") or "plan")
        sent = 0
        if deliver != "none":
            for other_id, sess in list(self.sessions.items()):
                other = self.store.task(other_id)
                if other_id == task_id or other is None or other.status != Status.RUNNING:
                    continue
                if deliver == "plan" and other.plan_id != t.plan_id:
                    continue
                note = f"Note from {t.id} ({t.title}), working in parallel [{kind}]: {text}"
                if sess.send_message(note) != "live":    # delivered with that task's next run
                    key = f"mail:{other_id}"
                    self.store.set_setting(key, [*self.store.get_setting(key, []), note])
                sent += 1
        where = "this plan" if deliver == "plan" else "all plans"
        return (f"Shared with {sent} running session(s). Later tasks in {where} get it in their briefing."
                if deliver != "none" else "Recorded; later tasks in this plan get it in their briefing.")

    def question_limits(self, task: Task) -> list[str]:
        """What the task's agent can't do when it asks a question, for its inbox item (T41): the capabilities it
        lacks, in words, so that the user knows why the question has no live window or no answer options."""
        caps = self.capabilities_for(task)
        if caps is None:
            return []
        agent = task.agent or default_backend_name(self.config)
        out = []
        if not caps.live_questions:
            out.append(f"agent '{agent}' can't wait for an answer while it runs (capability `live_questions` is "
                       "off): its run ended with this question, and your answer starts its next run")
        if caps.workgang_tools == "markers":
            out.append(f"agent '{agent}' asks in plain text through its output (capability `workgang_tools` is "
                       "`markers`): there are no answer options, so answer in your own words")
        return out

    # ==== live questions =======================================================================
    def live_wait_seconds(self) -> float:
        key = "questions.live_wait_min_unattended" if self.mode == Mode.UNATTENDED else "questions.live_wait_min_attended"
        return max(0.0, float(self.config.get(key, 0) or 0) * 60)

    async def _ask_live(self, task_id: str, bridge: Bridge, questions: list[dict[str, Any]], context: str,
                        source: str) -> dict[str, Any] | None:
        """Show questions in the inbox and wait (session still running) for a live answer.

        Returns the response, or None after the wait window; the inbox item then stays open and the
        task parks once the session ends its turn."""
        wait = self.live_wait_seconds()
        item = self.store.add_inbox(task_id, InboxType.QUESTION, {
            "questions": questions, "context": context, "source": source,
            "live": wait > 0, "live_until": time.time() + wait})
        bridge.question_item = item.id
        if wait <= 0:
            return None
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.live_waits[item.id] = fut
        try:
            response = await asyncio.wait_for(asyncio.shield(fut), timeout=wait)
        except asyncio.TimeoutError:
            self.store.update_inbox_payload(item.id, live=False)
            self.store.emit("question_parked", {"item": item.id}, task_id=task_id)
            return None
        finally:
            self.live_waits.pop(item.id, None)
        bridge.question_item = None
        return response

    def _validator(self, task: Task):
        def validate(proposed: list[dict[str, Any]]) -> str | None:
            if task.kind != Kind.PLAN:
                return "only planning tasks may propose tasks"
            try:
                self._materialise_proposal(task, proposed, dry_run=True)
            except (ValueError, KeyError) as e:
                return str(e)
            return None
        return validate

    async def _run(self, task_id: str, cwd: Path, message: str, pending: str = "") -> None:
        """One run of the task's session. A resume the backend refuses because it doesn't know the session (its
        transcript was deleted, or it came from another machine or agent) is not the task's failure: the session
        id is dropped and the same run starts a fresh session with the full briefing plus ``pending`` (T9)."""
        if not await self._run_once(task_id, cwd, message):
            return
        t = self.store.task(task_id)
        if t is None or t.status != Status.RUNNING or t.taken_over:
            self.running.pop(task_id, None)
            return
        old = t.session_id or ""
        t = self.store.update_task(task_id, session_id=None, context_tokens=0)
        self.store.emit("reconcile", {"code": "session_lost", "session_id": old}, task_id=task_id, actor="system",
                        reason=f"the agent no longer knows session {old}; starting a fresh session with the full "
                               "briefing")
        queued = self.store.get_setting(f"mail:{task_id}", [])
        if queued:
            self.store.set_setting(f"mail:{task_id}", [])
        now = "\n\n".join([*([pending] if pending else []), *queued])
        fresh = ctxmod.build_prompt(self.repo, self.store, t, self.config, now=now)
        model, effort = self.model_for(t)
        self.store.emit("run_start", {"message": fresh[:4000], "resume": False, "session_lost": True,
                                      "model": model, "effort": effort, "agent": t.agent}, task_id=task_id)
        await self._run_once(task_id, cwd, fresh)

    async def _run_once(self, task_id: str, cwd: Path, message: str) -> bool:
        """Run one session to its end and act on the outcome. True (and nothing acted on): a resume failed because
        the backend doesn't know the session; the caller starts a fresh one."""
        task = self.store.task(task_id)
        assert task is not None
        backend = self.backend_for(task)
        resumes = bool(task.session_id) and backend.capabilities().resume
        spec = self._spec(task, cwd, message)
        host = self._host(task, spec)
        bridge = host.bridge
        run_id = self.store.start_run(task_id, task.session_id, str(self.mode), str(task.kind), spec.budget_usd,
                                      model=spec.model)
        spec.run_id = run_id
        if spec.budget_usd is not None:
            self.store.emit("budget", {"usd": spec.budget_usd}, task_id=task_id)
        limiter = SessionLimiter(self.allowance_for(task))
        self._cap_hits.pop(task_id, None)
        if limiter.allowance:
            self.store.emit("allowance", {k: {"left": round(v[0], 4), "cap": v[1]}
                                          for k, v in limiter.allowance.items()}, task_id=task_id)
        session: Session | None = None
        try:
            if resumes:
                session = await backend.resume(task.session_id or "", message, spec, host)
            else:
                session = await backend.start(spec, host)
            self.sessions[task_id] = session
            terminal = await self._drive(task_id, session, spec, limiter=limiter)
        except asyncio.CancelledError:
            self._record_end(task_id, spec, session, "interrupted", reason="stopped",
                             by=self._stop_by.pop(task_id, "shutdown"))
            self._end_run_with_usage(run_id, task_id, session, limiter, result="cancelled")
            self.running.pop(task_id, None)
            self._stash_mail(task_id, session)
            raise
        except sqlite3.Error:
            raise           # recording the session's events failed: _guarded puts the task back (T10)
        except Exception as e:
            # (an exception the session classifies, such as a dropped connection, arrives as its failed event)
            self._record_end(task_id, spec, session, "failed", code="crashed", message=f"{type(e).__name__}: {e}",
                             retry_at=None)
            if resumes and _stale_session(str(e)):
                self.store.end_run(run_id, result="session_lost")
                self._stash_mail(task_id, session)
                return True
            self.store.end_run(run_id, result="crashed")
            self.running.pop(task_id, None)
            self._stash_mail(task_id, session)
            self._fail(task_id, f"runner crashed: {type(e).__name__}: {e}", actor="backend")
            return False
        if resumes and terminal.event == "failed" and _session_lost(terminal.payload):
            self.store.end_run(run_id, result="session_lost")
            self._stash_mail(task_id, session)
            return True
        self.running.pop(task_id, None)
        self._stash_mail(task_id, session)
        result = to_result(terminal, session.usage(), session.ref or task.session_id)
        if limiter.hit is not None:
            self._cap_hits[task_id] = limiter.hit
        self.store.end_run(run_id, session_id=result.session_id, turns=max(result.turns, limiter.turns),
                           **result.ledger(), context_tokens=result.context_tokens,
                           result="cap" if limiter.hit is not None and not bridge.signalled
                           else _run_label(bridge, result))
        self.store.add_spend(task_id, result.cost_usd, result.cost_source)
        if result.session_id:
            self.store.update_task(task_id, session_id=result.session_id)
        if result.context_tokens:
            self.store.update_task(task_id, context_tokens=result.context_tokens)
        try:
            await self._handle_result(task_id, bridge, result)
        except sqlite3.Error:
            raise           # the database refused a write: _guarded puts the task back once it takes writes again
        except Exception as e:
            log.exception("handling result failed")
            if self._git_busy(task_id, e):
                self.poke()
                return False
            self._fail(task_id, f"internal error handling result: {e}", actor="system")
        else:
            self._git_busy_count.pop(task_id, None)
        self.poke()
        return False

    def _git_busy(self, task_id: str, error: BaseException) -> bool:
        """A git call failed for a passing reason while the session's result was handled (a lock file, a file another
        process still holds open: on Windows a killed process's child can keep one for a moment). If the task is still
        running, it goes back to ready like a lost run end (``_reclaim_runs``), at most ``GIT_BUSY_RETRIES`` times in
        a row, instead of into error (T91)."""
        t = self.store.task(task_id)
        if not (isinstance(error, GitError) and not isinstance(error, WorktreeTampered) and t is not None
                and t.status == Status.RUNNING
                and (merge.is_transient(error) or _FILE_BUSY.search(str(error)))):
            return False
        n = self._git_busy_count.get(task_id, 0) + 1
        if n > GIT_BUSY_RETRIES:
            self._git_busy_count.pop(task_id, None)
            return False
        self._git_busy_count[task_id] = n
        self._reclaim[task_id] = f"git was busy ({n} of {GIT_BUSY_RETRIES}): {str(error)[:500]}"
        self.warnings.append(f"{task_id}: git was busy while its result was handled; the task is retried")
        return True

    async def _handle_result(self, task_id: str, bridge: Bridge, result: Any) -> None:
        t = self.store.task(task_id)
        assert t is not None
        if t.taken_over or t.status != Status.RUNNING:
            return
        if bridge.proposed is not None:
            self._materialise_proposal(t, bridge.proposed)
        hit = self._cap_hits.pop(task_id, None)
        if hit is not None and not bridge.signalled:
            # T45: the session used up its wall-clock, turn or token allowance (stopped mid-run, or found over it when
            # its usage arrived at the end). Like a spending cap: it waits in the inbox to be resumed.
            self._fail(task_id, f"The session was stopped: {hit['text']}. Raise or reset the caps (Ledger page or "
                                "[limits] in the config), then retry; the session resumes where it stopped with a "
                                "fresh session allowance.",
                       extra={"kind": "budget", "cap": hit["cap"], "dimension": hit["dimension"],
                              "used": hit["used"], "limit": hit["limit"], "cost_usd": result.cost_usd},
                       actor="system")
            return
        if result.budget_exceeded and not bridge.signalled:
            cap = f"${result.cost_usd:.2f}"
            self._fail(task_id, f"The session reached its spending cap ({cap}) and was stopped. Raise or reset the "
                                "caps on the Ledger page, then retry; the session resumes where it stopped.",
                       extra={"kind": "budget", "cost_usd": result.cost_usd}, actor="backend")
            return
        if result.rate_limited_until is not None and not bridge.signalled:
            self._park_rate_limited(task_id, result)
            return
        if result.code == "auth" and not bridge.signalled:
            self._park_auth(task_id, result)
            return
        if result.code == "network" and not bridge.signalled:
            self._retry_network(task_id, result)
            return
        if self.store.get_setting(f"session_retry:{task_id}", None) is not None:
            self.store.set_setting(f"session_retry:{task_id}", None)   # the connection held this time
        if bridge.permission:
            self.store.set_status(task_id, Status.NEEDS_INPUT, actor="agent", reason="the agent asked for a permission")
            self.store.add_inbox(task_id, InboxType.PERMISSION, bridge.permission)
        elif bridge.questions:
            self.store.set_status(task_id, Status.NEEDS_INPUT, actor="agent", reason="the agent asked the user a question")
            item = self.store.inbox_item(bridge.question_item) if bridge.question_item else None
            if item and item.open:
                self.store.update_inbox_payload(item.id, live=False)
            else:
                payload = {"questions": bridge.questions, "context": bridge.question_context}
                if limits := self.question_limits(t):
                    payload["limitations"] = limits
                self.store.add_inbox(task_id, InboxType.QUESTION, payload)
        elif bridge.review:
            payload = {**bridge.review, "drafts": self._drafts_of(task_id)}
            if payload["drafts"]:
                payload["lint"] = self.lint_drafts(task_id)
                if self.critique_applies(t):
                    payload["critique"] = await self._critique(t, payload["lint"])
                    payload["lint"] = _with_critique(payload["lint"], payload["critique"])
                    t = self.store.task(task_id)
                    if t is None or t.taken_over or t.status != Status.RUNNING:
                        return     # stopped or taken over while the critic read the proposal
            self.store.set_status(task_id, Status.NEEDS_INPUT, actor="agent", reason="the agent requested a review")
            self.store.add_inbox(task_id, InboxType.REVIEW, payload)
        elif bridge.blocked:
            self.store.set_status(task_id, Status.NEEDS_INPUT, actor="agent", reason="the agent reported it is blocked")
            self.store.add_inbox(task_id, InboxType.ERROR, {"kind": "blocked", "reason": bridge.blocked})
        elif bridge.completed is not None:
            await self.complete(task_id, bridge.completed)
        elif result.is_error:
            self._fail(task_id, result.error or "session failed", actor="backend")
        else:
            self._fail(task_id, "session ended without calling complete_task / ask_user / request_review",
                       actor="agent")

    # ---- failures that say nothing about the work: usage limits, sign-in, the network (T10) ----
    def _park_rate_limited(self, task_id: str, result: Any) -> None:
        """A usage or rate limit: no session starts until it resets (``paused_until``), the task waits as ready with
        its session kept, and the inbox says when work resumes. No fix attempt is used; the item closes by itself
        when the task starts again, and answering it ("retry") lifts the pause at once."""
        now = time.time()
        told = result.rate_limited_until or 0.0
        until = told if told > now else now + 60 * float(self.config.get("limits.usage_limit_backoff_min", 30))
        self.store.set_setting("paused_until", max(until, self.paused_until))
        at = time.strftime("%H:%M", time.localtime(until))
        with self.store.transaction():
            self.store.set_status(task_id, Status.READY, pending_message="Continue where you left off.",
                                  error=result.error, actor="backend", code="rate_limit",
                                  reason=f"the backend hit a usage limit; paused until {at}")
            self.store.emit("rate_limit", {"until": until, "error": result.error, "told": bool(told)},
                            task_id=task_id)
            self._replace_parked_item(task_id, "rate_limit", {
                "reason": (f"The agent hit a usage or rate limit. No session starts until {at} (retry after "
                           f"{max(0, round(until - now))} s{'' if told else ', an estimate: the agent did not say'}); "
                           f"then {task_id} carries on where it stopped. Nothing needs doing; answer 'retry' to try "
                           "sooner."),
                "error": result.error[:2000], "retry_at": until, "retry_after_s": max(0.0, round(until - now, 1))})

    def _park_auth(self, task_id: str, result: Any) -> None:
        """The agent's sign-in expired or was refused: the task waits for the user (needs_input) with its session
        kept, no other session starts (scheduling reason ``auth``), and one inbox item says what to fix. Answering
        it ("retry") resumes every task parked on the sign-in. No fix attempt is used."""
        msg = result.error or "authentication failed"
        with self.store.transaction():
            self.store.set_setting("auth_failed", {"message": msg[:2000], "task": task_id, "at": time.time()})
            self.store.set_status(task_id, Status.NEEDS_INPUT, error=msg[:20_000], actor="backend", code="auth",
                                  reason="the agent's sign-in failed; waiting for you to renew it")
            self.store.emit("auth_failed", {"error": msg[:2000]}, task_id=task_id, actor="backend")
            self._replace_parked_item(task_id, "auth", {
                "reason": (f"The agent's sign-in failed: {msg[:500]}\n\nRenew it (for Claude Code: `claude /login`, "
                           "or set a valid ANTHROPIC_API_KEY), then answer 'retry'. No sessions start until then; "
                           f"{task_id} resumes where it stopped."), "error": msg[:2000]})

    def _retry_network(self, task_id: str, result: Any) -> None:
        """The connection dropped during the session: retried after ``limits.session_retry_s`` (30 s, 2 min, 10 min;
        T2 decision 6) with the session kept and no fix attempt used, then error plus an inbox item."""
        delays = [float(x) for x in (self.config.get("limits.session_retry_s") or (30, 120, 600))]
        key = f"session_retry:{task_id}"
        n = int((self.store.get_setting(key, None) or {}).get("count", 0))
        if n >= len(delays):
            self.store.set_setting(key, None)
            self._fail(task_id, f"the connection to the agent dropped {n + 1} times in a row; last error: "
                                f"{result.error}", extra={"kind": "network", "attempts": n + 1}, actor="backend")
            return
        at = time.time() + delays[n]
        with self.store.transaction():
            self.store.set_setting(key, {"count": n + 1, "retry_at": at, "error": result.error[:500]})
            self.store.set_status(task_id, Status.READY, pending_message="Continue where you left off.",
                                  error=result.error[:20_000], actor="backend", code="network",
                                  reason=f"the connection dropped during the session; retry {n + 1} of {len(delays)} "
                                         f"in {delays[n]:g} s without using a fix attempt")
            self.store.emit("session_retry", {"code": "network", "attempt": n + 1, "of": len(delays),
                                              "retry_at": at, "error": result.error[:2000]}, task_id=task_id)

    def _replace_parked_item(self, task_id: str, kind: str, payload: dict[str, Any]) -> None:
        for it in self.store.inbox(task_id=task_id):
            if it.payload.get("kind") == kind:
                self.store.resolve_inbox(it.id, {"closed": "superseded"})
        self.store.add_inbox(task_id, InboxType.ERROR, {"kind": kind, **payload})

    def retry_wait(self, t: Task) -> float | None:
        """When a task waiting out a network retry may start again (None: it isn't waiting)."""
        got = self.store.get_setting(f"session_retry:{t.id}", None)
        at = float(got.get("retry_at") or 0) if isinstance(got, dict) else 0.0
        return at if at > time.time() else None

    async def _resume_parked(self, item: Any, response: dict[str, Any]) -> None:
        """The user answered a usage-limit or sign-in item: lift the pause or the sign-in block and carry on."""
        kind = item.payload.get("kind")
        self.store.resolve_inbox(item.id, response)
        if kind == "rate_limit":
            self.store.set_setting("paused_until", 0.0)
            self.store.emit("rate_limit", {"until": 0, "cleared_by": "user"}, task_id=item.task_id, actor="user")
            return
        self.store.set_setting("auth_failed", None)
        others = [it for it in self.store.inbox() if it.payload.get("kind") == "auth"]
        for it in others:
            self.store.resolve_inbox(it.id, {"closed": "sign-in renewed"})
        for it in [item, *others]:
            t = self.store.task(it.task_id)
            if t is not None and t.status == Status.NEEDS_INPUT and not self.store.inbox(task_id=t.id):
                self.store.set_status(t.id, Status.READY, pending_message="Continue where you left off.", error="",
                                      actor="user", code="auth", reason="the user renewed the agent's sign-in")

    def _fail(self, task_id: str, error: str, extra: dict[str, Any] | None = None, actor: str = "system") -> None:
        t = self.store.task(task_id)
        if t is None:
            return
        if (extra or {}).get("kind") != TAMPERED:
            # C1: the failure that follows a refused .git file (a failed merge, a crashed run) never replaces the
            # inbox item that says what happened
            if task_id in self._tampered and self._tampered_item(task_id) is None:
                self._park_tampered(task_id)
            if self._tampered_item(task_id) is not None:
                self.store.emit("error", {"error": error[:2000]}, task_id=task_id)
                return
        with self.store.transaction():   # all or nothing: never an error status without its inbox item (T91)
            if t.status != Status.ERROR:
                first = next((line for line in error.splitlines() if line.strip()), "failed")
                self.store.set_status(task_id, Status.ERROR, error=error[:20_000], actor=actor, code="error",
                                      reason=first)
            self.store.close_inbox_for(task_id)
            self.store.add_inbox(task_id, InboxType.ERROR, {"kind": "error", "reason": error[:20_000], **(extra or {})})
            self.store.emit("error", {"error": error[:2000]}, task_id=task_id)

    def _tampered_item(self, task_id: str) -> Any:
        return next((it for it in self.store.inbox(task_id=task_id)
                     if it.type == InboxType.ERROR and it.payload.get("kind") == TAMPERED), None)

    def _worktree_tampered(self, task_id: str, worktree: Path, detail: str) -> None:
        """``Git.on_tampered`` (security finding C1): a worktree's ``.git`` file no longer names the git directory
        Workgang created, so every git call there and every sandboxed launch is refused. Called by git, often in a
        worker thread and inside a store transaction the refusal then rolls back, so the task is parked from the
        scheduler's loop (``_park_tampered``); a ``_fail`` that comes first parks it with this item instead."""
        self._tampered[task_id] = (str(worktree), detail)
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = self._aloop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._park_tampered_soon, task_id)
                return
            except RuntimeError:    # closed meanwhile
                pass
        self._park_tampered_soon(task_id)

    def _park_tampered_soon(self, task_id: str) -> None:
        try:
            self._park_tampered(task_id)
        finally:
            self._tampered.pop(task_id, None)

    def _park_tampered(self, task_id: str) -> None:
        """Record a refused worktree (``_worktree_tampered``), stop the task's live session and park the task in error
        with an inbox item that says what to check. Once per refusal: nothing happens while that item is open."""
        if task_id not in self._tampered:
            return
        worktree, detail = self._tampered[task_id]
        text = (f"Workgang refused to run git in {worktree}: its .git file no longer names the git directory "
                f"Workgang created ({detail}). A session can write that file, and a redirected one would make "
                "Workgang's own git calls run the session's hooks and config on this computer, or change what the "
                "sandbox mounts. Nothing was committed, rebased or merged from this worktree since the change.\n\n"
                "Look at the worktree's .git file and any folder it names before you do anything else. Then cancel "
                "or reject the task, or delete the worktree folder and retry: Workgang creates a fresh worktree "
                "from the task's branch.")
        data = {"worktree": worktree, "detail": detail[:2000]}
        t = self.store.task(task_id)
        if t is None:   # the integration worktree, or a folder no task owns
            self.store.emit("worktree_tampered", data, actor="system",
                            reason=f"refused git in {Path(worktree).name}: its .git file was changed")
            self.warnings.append(text)
            return
        if self._tampered_item(task_id) is not None:
            return
        with self.store.transaction():
            self.store.emit("worktree_tampered", data, task_id=task_id, actor="system",
                            reason="refused git in the task's worktree: its .git file was changed")
            self._fail(task_id, text, extra={"kind": TAMPERED, **data}, actor="system")
        run = self.running.get(task_id)
        if run is not None and not run.done():   # its session may still be writing into the worktree
            def stop() -> None:
                self._track(asyncio.ensure_future(self._stop_run(task_id, by="system")))
            try:
                run.get_loop().call_soon_threadsafe(stop)
            except RuntimeError:     # the loop is closed: nothing left to stop
                pass

    # ==== proposals (planner output) ===========================================================
    def _drafts_of(self, task_id: str) -> list[str]:
        return list(self.store.get_setting(f"drafts:{task_id}", []))

    def _materialise_proposal(self, planner: Task, proposed: list[dict[str, Any]], dry_run: bool = False) -> list[Task]:
        if not proposed:
            raise ValueError("no tasks proposed")
        keys = [str(p.get("key") or "") for p in proposed]
        if any(not k for k in keys) or len(set(keys)) != len(keys):
            raise ValueError("every proposed task needs a unique 'key'")
        old_drafts = set(self._drafts_of(planner.id))
        existing = {t.id: t for t in self.store.tasks() if t.id not in old_drafts}
        key_to_id: dict[str, str] = {}
        base = max([specs.numeric_suffix(i) for i in [*existing, *old_drafts]] + [0])
        for i, k in enumerate(keys):
            key_to_id[k] = f"T{base + i + 1}"
        new: list[Task] = []
        for p in proposed:
            kind = Kind(str(p.get("kind", "build")))
            if kind == Kind.PLAN:
                raise ValueError("proposed tasks cannot be planning tasks")
            deps = []
            for d in p.get("depends_on") or []:
                d = str(d)
                if d in key_to_id:
                    deps.append(key_to_id[d])
                elif d in existing:
                    deps.append(d)
                else:
                    raise ValueError(f"unknown dependency '{d}' in task '{p.get('key')}'")
            new.append(Task(id=key_to_id[str(p["key"])], plan_id=planner.plan_id, title=str(p.get("title", p["key"])),
                            kind=kind, status=Status.DRAFT, depends_on=deps,
                            body=planlint.with_body_fields(str(p.get("description", "")), p),
                            estimate=float(p.get("estimate", 1.0) or 1.0),
                            scope=scopes.normalise_patterns(p.get("scope")),
                            model=str(p.get("model") or "").strip(),
                            acceptance=_proposed_acceptance(p), sizing=normalise_sizing(p),
                            effort=str(p.get("effort") or "").strip() if str(p.get("effort") or "").strip() in EFFORTS
                            else ""))
        dag.validate([*existing.values(), *new])
        if dry_run:
            return new
        # replace earlier drafts from this planner
        for tid in old_drafts:
            if (ot := self.store.task(tid)) and ot.status == Status.DRAFT:
                self.store.db.execute("DELETE FROM tasks WHERE id=?", (tid,))
                specs.task_path(self.repo, ot.plan_id, tid).unlink(missing_ok=True)
        for t in new:
            self.store.insert_task(t)
            self.store.bump_counter_to("T", specs.numeric_suffix(t.id))
        self.store.set_setting(f"drafts:{planner.id}", [t.id for t in new])
        self.store.emit("proposal", {"tasks": [t.id for t in new]}, task_id=planner.id)
        return new

    # ==== plan critique (T22) ===================================================================
    def critique_applies(self, planner: Task) -> bool:
        return bool(self.config.get("plan.critique")) and planner.kind == Kind.PLAN

    def critique_of(self, planner_id: str) -> dict[str, Any] | None:
        """The last critique of a planner's proposal, or None (cleared when its drafts are approved or rejected)."""
        got = self.store.get_setting(f"critique:{planner_id}", None)
        return got if isinstance(got, dict) else None

    async def _critique(self, planner: Task, lint: dict[str, Any]) -> dict[str, Any]:
        """A fresh, read-only session with a critic's briefing reads a planner's drafts and lists objections.

        Runs after the planner proposes and before the review reaches the inbox. Advisory only: it never edits,
        approves or rejects the plan, and a critic that fails or can't run just leaves a note on the review.
        Returns ``{"state": "done" | "skipped" | "failed", "objections", "verdict", "agent", "model", ...}``."""
        task_id = planner.id
        drafts = [d for d in (self.store.task(i) for i in self._drafts_of(task_id)) if d is not None]
        agent = (str(self.config.get("plan.critique_agent") or "").strip()
                 or str(self.config.get("gate.reviewer_agent") or "").strip() or default_backend_name(self.config))
        out: dict[str, Any] = {"state": "skipped", "objections": "", "verdict": "", "agent": agent, "model": "",
                               "drafts": [d.id for d in drafts], "at": time.time()}

        def done(**kw: Any) -> dict[str, Any]:
            out.update(kw)
            self.store.set_setting(f"critique:{task_id}", out)
            self.store.emit("critique", {"state": out["state"], "verdict": out["verdict"],
                                         "objections": out["objections"][:4000], "reason": out.get("reason", ""),
                                         "agent": agent, "model": out["model"]}, task_id=task_id)
            return out

        try:
            backend = self.critic_backend()
        except ValueError as e:
            return done(reason=str(e))
        caps = backend.capabilities()
        budget = self.budget_for(planner)
        if budget is not None and budget < 0.01:
            return done(reason="no spending budget left for a critique session")
        if self.mode == Mode.UNATTENDED and budget is not None and not caps.reports_cost:
            return done(reason=f"agent '{agent}' reports no cost and a dollar cap is set; unattended mode doesn't "
                               "start it (T38 decision 3)")
        wt = self.git.worktree_path(task_id)
        cwd = wt if wt.exists() else self.repo
        prompt = ctxmod.critique_prompt(self.repo, self.store, planner, drafts, lint, self.config)
        spec = self._spec(planner, cwd, prompt, role="reviewer")
        model, effort = self.model_for(planner)
        spec.model = (str(self.config.get("plan.critique_model") or "") or model) if caps.model_selection else ""
        spec.effort = effort if effort in caps.efforts else ""
        # read-only: the reviewer allowlist plus live grants for kind "reviewer", and never a file write
        spec.allow = [*self.config.allow_list("reviewer"), *self.granted_patterns().get("reviewer", [])]
        spec.write_scope, spec.scope_always = [], []

        def check(tool: str, args: dict[str, Any]) -> tuple[bool, str]:
            if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                return False, "the plan critic is read-only"
            return permissions.check(tool, args, spec.allow, cwd, [], [])

        bridge = Bridge()
        host = BridgeHost(bridge, cwd=cwd, role="reviewer", check=check)
        out["model"] = spec.model
        self.store.emit("critique", {"state": "start", "agent": agent, "model": spec.model,
                                     "drafts": out["drafts"]}, task_id=task_id)
        run_id = self.store.start_run(task_id, None, str(self.mode), "critic", spec.budget_usd, model=spec.model)
        spec.run_id = run_id
        me = asyncio.current_task()
        if me is not None:
            self.running[task_id] = me    # the critic occupies the planner's slot
        session: Session | None = None
        try:
            session = await backend.start(spec, host)
            terminal = await self._drive(task_id, session, spec, track_session=False)
            result = to_result(terminal, session.usage(), None)
        except asyncio.CancelledError:
            self._record_end(task_id, spec, session, "interrupted", reason="stopped",
                             by=self._stop_by.pop(task_id, "shutdown"))
            self.store.end_run(run_id, result="cancelled")
            raise
        except Exception as e:
            self._record_end(task_id, spec, session, "failed", code="crashed", message=f"{type(e).__name__}: {e}",
                             retry_at=None)
            self.store.end_run(run_id, result="crashed")
            return done(state="failed", reason=f"critic crashed: {type(e).__name__}: {e}")
        finally:
            if self.running.get(task_id) is me:
                self.running.pop(task_id, None)
        verdict = bridge.review_verdict
        self.store.end_run(run_id, turns=result.turns, **result.ledger(),
                           result="critique" if verdict else "error")
        self.store.add_spend(task_id, result.cost_usd, result.cost_source)
        if verdict is None:
            return done(state="failed", cost_usd=result.cost_usd,
                        reason="the critic ended without giving its objections" + (f": {result.error}" if result.error else ""))
        objections = verdict["comments"] if verdict["verdict"] == "changes" else ""
        return done(state="done", verdict="objections" if objections else "none", objections=objections,
                    notes=verdict["comments"] if not objections else "", cost_usd=result.cost_usd)

    def lint_limits(self) -> planlint.Limits:
        return planlint.Limits.from_config(self.config.get)

    def lint_drafts(self, planner_id: str, only: list[str] | None = None,
                    decisions: DraftDecisions | None = None) -> dict[str, Any]:
        """Plan lint (T21) on a planner's drafts (or the ``only`` subset of them), beside every other task.
        ``decisions`` (T23): lint the drafts as the review response would leave them: edits applied, rejected drafts
        left out (but still known, as rejected tasks, so a dependency on one is flagged rather than unknown)."""
        drafts = set(self._drafts_of(planner_id) if only is None else only)
        tasks = self.store.tasks()
        if decisions is not None:
            drafts -= set(decisions.rejected)
            tasks = [Task(**{**t.__dict__, **decisions.edits[t.id]}) if t.id in decisions.edits else
                     Task(**{**t.__dict__, "status": Status.REJECTED}) if t.id in decisions.rejected else t
                     for t in tasks]
        subjects = [t for t in tasks if t.id in drafts and t.status == Status.DRAFT]
        context = [t for t in tasks if t.id not in drafts and t.status != Status.DRAFT]
        found = planlint.lint(subjects, context, {p.id: p.scope for p in self.store.plans()}, self.lint_limits())
        return planlint.report(found)

    def _plan_lint_gate(self, t: Task, response: dict[str, Any], actor: str,
                        decisions: DraftDecisions | None = None) -> dict[str, Any] | None:
        """Before a planner's review is approved: refuse while its drafts (as the response leaves them: edited,
        some rejected) have lint errors, unless the response carries ``override: true`` from a person. Returns the
        overridden report (to be logged), else None."""
        if t.kind != Kind.PLAN or str(response.get("verdict", "approve")) != "approve" or not self._drafts_of(t.id):
            return None
        rep = self.lint_drafts(t.id, decisions=decisions)
        if rep["ok"]:
            return None
        if not response.get("override"):
            first = "; ".join(f["message"] for f in rep["findings"] if f["severity"] == planlint.ERROR)
            raise ValueError(f"the proposed plan has {rep['errors']} lint error(s): {first[:1500]}. Request changes, "
                             "or approve with an explicit override")
        self._require_person(actor, "override plan lint errors")
        return rep

    def _log_lint_override(self, t: Task, rep: dict[str, Any], response: dict[str, Any]) -> str:
        reason = str(response.get("override_reason") or response.get("text") or "").strip()
        errs = [f for f in rep["findings"] if f["severity"] == planlint.ERROR]
        self.store.emit("plan_lint_override", {"reason": reason, "errors": errs, "drafts": self._drafts_of(t.id)},
                        task_id=t.id, actor="user", reason=f"the user approved the plan despite {len(errs)} lint "
                        "error(s)" + (f": {reason}" if reason else ""))
        lines = "\n".join(f"- {f['rule']}: {f['message']}" for f in errs)
        return (f"Approved with a lint override ({len(errs)} error(s))" + (f": {reason}" if reason else "") +
                f"\n{lines}")

    def _activate_drafts(self, planner_id: str) -> tuple[list[Path], list[str]]:
        """Turn a planner's remaining drafts live. Returns the spec files to commit and the approved task ids."""
        files: list[Path] = []
        approved: list[str] = []
        plan_dir = None
        for tid in self._drafts_of(planner_id):
            t = self.store.task(tid)
            if t and t.status == Status.DRAFT:
                t = self.store.set_status(tid, Status.BLOCKED, actor="user",
                                          reason=f"proposal from {planner_id} was approved")
                files.append(specs.write_task(self.repo, t))
                approved.append(tid)
                plan_dir = specs.task_path(self.repo, t.plan_id, tid).parent
        if plan_dir:  # deleted drafts from earlier proposals
            files.append(plan_dir)
        self.store.set_setting(f"drafts:{planner_id}", [])
        return files, approved

    # ==== per-draft decisions on a plan review (T23) ============================================
    DRAFT_ACTIONS = ("accept", "edit", "reject")
    DRAFT_EDIT_FIELDS = EDIT_FIELDS

    def _draft_decisions(self, t: Task, response: dict[str, Any]) -> DraftDecisions | None:
        """Read and validate the per-draft part of an approving plan review response, without changing anything.

        ``response["drafts"]`` maps a draft's id to ``"accept"``, ``"reject"`` or an object ``{"action": "accept" |
        "edit" | "reject", "reason": str, "fields": {...}}`` (``fields``, the edited spec fields, may also sit at the
        top level of the object; ``action`` defaults to ``edit`` when there are fields). Drafts not listed are
        accepted unchanged, so a plain approve still approves them all. Only for an ``approve`` verdict."""
        raw = response.get("drafts")
        if raw in (None, {}, []) or t.kind != Kind.PLAN or str(response.get("verdict", "approve")) != "approve":
            return None
        if isinstance(raw, list):   # [{"id": ..., "action": ...}, ...]
            if not all(isinstance(x, dict) and x.get("id") for x in raw):
                raise ValueError("each per-draft decision needs an 'id'")
            raw = {str(x["id"]): x for x in raw}
        if not isinstance(raw, dict):
            raise ValueError("'drafts' maps a proposed task's id to accept, edit or reject")
        drafts = self._drafts_of(t.id)
        out = DraftDecisions()
        edits_raw: dict[str, dict[str, Any]] = {}
        for tid, d in raw.items():
            tid = str(tid)
            if tid not in drafts:
                raise ValueError(f"{tid} is not one of {t.id}'s proposed tasks ({', '.join(drafts) or 'none'})")
            if isinstance(d, str):
                d = {"action": d}
            if not isinstance(d, dict):
                raise ValueError(f"{tid}: a decision is 'accept', 'reject' or an object with an action")
            fields = dict(d.get("fields") or {})
            fields.update({k: v for k, v in d.items() if k in self.DRAFT_EDIT_FIELDS})
            action = str(d.get("action") or ("edit" if fields else "accept")).strip().lower()
            if action not in self.DRAFT_ACTIONS:
                raise ValueError(f"{tid}: unknown action {action!r} (one of {', '.join(self.DRAFT_ACTIONS)})")
            if action == "reject":
                out.rejected[tid] = str(d.get("reason") or d.get("text") or "").strip()[:500]
            elif action == "edit" and fields:
                unknown = sorted(str(k) for k in fields if k not in self.DRAFT_EDIT_FIELDS)
                if unknown:
                    raise ValueError(f"{tid}: cannot edit {', '.join(unknown)}")
                edits_raw[tid] = fields
        for tid, fields in edits_raw.items():
            try:
                checked = self._checked_edit(tid, fields, graph_edits=edits_raw)
            except dag.CycleError as e:
                raise ValueError(f"{tid}: the edit makes a dependency cycle: {e}") from e
            except (ValueError, TypeError) as e:
                raise ValueError(f"{tid}: {e}") from e
            if checked.get("kind") == Kind.PLAN:
                raise ValueError(f"{tid}: proposed tasks cannot be planning tasks")
            out.edits[tid] = checked
        return out

    def _apply_draft_decisions(self, planner: Task, decisions: DraftDecisions) -> list[str]:
        """Apply validated per-draft decisions: edit drafts in place, reject the others (status ``rejected``, no
        longer drafts of the planner) and flag their dependants. Returns the flagged dependants."""
        for tid, fields in decisions.edits.items():
            if (d := self.store.task(tid)) and d.status == Status.DRAFT:
                self.store.update_task(tid, actor="user", **fields)
                self.store.emit("draft_edited", {"fields": sorted(fields)}, task_id=tid, actor="user",
                                reason=f"edited in the review of {planner.id}")
        flagged: list[str] = []
        for tid, why in decisions.rejected.items():
            if (d := self.store.task(tid)) and d.status == Status.DRAFT:
                self.store.set_status(tid, Status.REJECTED, actor="user",
                                      reason=f"the user rejected it in the review of {planner.id}"
                                      + (f": {why}" if why else ""))
            for dep in dag.dependants(self.store.tasks()).get(tid, []):
                if dep not in decisions.rejected and dep not in flagged:
                    flagged.append(dep)
            self._flag_dependants(tid)
        if decisions.rejected:
            self.store.set_setting(f"drafts:{planner.id}",
                                   [x for x in self._drafts_of(planner.id) if x not in decisions.rejected])
        self.store.set_setting(f"draft_decisions:{planner.id}", {
            "rejected": decisions.rejected, "edited": sorted(decisions.edits), "flagged": flagged})
        return flagged

    async def _plan_approved(self, planner_id: str, approved: list[str]) -> None:
        """Record the approval of a planner's proposal (T23): the task ids that went live, the drafts rejected or
        edited on the way, and the main commit holding the approved specs."""
        dec = self.store.get_setting(f"draft_decisions:{planner_id}", None) or {}
        if not approved and not dec.get("rejected"):
            return
        sha = self.git.run("rev-parse", "--verify", "--quiet", self.git.main, check=False).stdout.strip()
        rejected = dict(dec.get("rejected") or {})
        self.store.emit("plan_approved", {"approved": approved, "rejected": sorted(rejected),
                                          "rejected_reasons": rejected, "edited": list(dec.get("edited") or []),
                                          "flagged": list(dec.get("flagged") or []), "main_sha": sha},
                        task_id=planner_id, actor="user", commit_sha=sha,
                        reason=f"approved {len(approved)} proposed task(s)"
                        + (f", rejected {len(rejected)}" if rejected else ""))
        self.store.set_setting(f"draft_decisions:{planner_id}", None)

    def _reject_drafts(self, planner_id: str) -> None:
        for tid in self._drafts_of(planner_id):
            t = self.store.task(tid)
            if t and t.status == Status.DRAFT:
                self.store.set_status(tid, Status.REJECTED, actor="user",
                                      reason=f"proposal from {planner_id} was rejected")
        self.store.set_setting(f"drafts:{planner_id}", [])

    # ==== completion & merge gate ==============================================================
    async def complete(self, task_id: str, summary: str, actor: str = "agent") -> None:
        t = self.store.task(task_id)
        assert t is not None
        self.store.close_inbox_for(task_id, "completed")
        self.store.update_task(task_id, outcome=summary)
        if t.kind == Kind.GRILL:
            await self._main_commit_async([ctxmod.append_decision(self.repo, t, summary)],
                                          f"workgang: decisions from {t.id}")
        if self.git.worktree_exists(task_id):
            if await contracts.hold(self, task_id, actor):   # T26: contract checks; changed published contract
                return
            if not await self._review_gate(task_id, actor):
                return
            await self._merge(task_id, actor)
        else:
            await self._finish(task_id, actor, "completed with no worktree to merge")

    # ==== reviewer ==============================================================================
    def reviewer_applies(self, t: Task) -> bool:
        return bool(self.config.get("gate.reviewer")) and str(t.kind) in (self.config.get("gate.reviewer_kinds") or [])

    async def _review_gate(self, task_id: str, actor: str = "agent") -> bool:
        """Run a read-only reviewer session on the task's diff. True = go on to the merge gate."""
        t = self.store.task(task_id)
        assert t is not None
        if not self.reviewer_applies(t):
            return True
        wt = self.git.worktree_path(task_id)
        await asyncio.to_thread(self.git.commit_all, wt, f"{t.title} (workgang: uncommitted work)", task_id)
        files = await asyncio.to_thread(self.git.changed_files, task_id)
        if not files:
            return True
        if t.status != Status.MERGING:
            self.store.set_status(task_id, Status.MERGING, actor=actor,
                                  reason="task completed; a reviewer checks the diff before the merge gate")
        prompt = ctxmod.reviewer_prompt(self.repo, self.store, t, files, self.git.main, self.config)
        spec = self._spec(t, wt, prompt, role="reviewer")
        # read-only: the reviewer allowlist plus live project grants for kind "reviewer"; nothing is spent
        spec.allow = [*self.config.allow_list("reviewer"), *self.granted_patterns().get("reviewer", [])]
        bridge = Bridge()
        host = BridgeHost(bridge, cwd=wt, role="reviewer",
                          check=lambda tool, args: permissions.check(tool, args, spec.allow, wt, spec.write_scope,
                                                                     spec.scope_always))
        self.store.emit("reviewer", {"state": "start", "files": files[:200], "model": spec.model}, task_id=task_id)
        run_id = self.store.start_run(task_id, None, str(self.mode), "reviewer", spec.budget_usd, model=spec.model)
        spec.run_id = run_id
        me = asyncio.current_task()
        if me is not None:
            self.running[task_id] = me    # the reviewer occupies the task's slot
        session: Session | None = None
        try:
            session = await self.reviewer_backend().start(spec, host)
            terminal = await self._drive(task_id, session, spec, track_session=False)
            result = to_result(terminal, session.usage(), None)
        except asyncio.CancelledError:
            self._record_end(task_id, spec, session, "interrupted", reason="stopped",
                             by=self._stop_by.pop(task_id, "shutdown"))
            self.store.end_run(run_id, result="cancelled")
            raise
        except Exception as e:
            self._record_end(task_id, spec, session, "failed", code="crashed", message=f"{type(e).__name__}: {e}",
                             retry_at=None)
            self.store.end_run(run_id, result="crashed")
            self._fail(task_id, f"reviewer crashed: {type(e).__name__}: {e}", actor="backend")
            return False
        finally:
            if self.running.get(task_id) is me:
                self.running.pop(task_id, None)
        verdict = bridge.review_verdict
        self.store.end_run(run_id, turns=result.turns, **result.ledger(),
                           result=f"review_{verdict['verdict']}" if verdict else "error")
        self.store.add_spend(task_id, result.cost_usd, result.cost_source)
        if verdict is None:
            self._fail(task_id, "The reviewer session ended without a verdict"
                                + (f": {result.error}" if result.error else ".") + " Retry to review again.",
                       actor="agent")
            return False
        self.store.emit("reviewer", {"state": "done", **verdict}, task_id=task_id)
        if verdict["verdict"] == "changes":
            await self._gate_failed(task_id, "review", verdict["comments"])
            return False
        return True

    async def _merge(self, task_id: str, actor: str = "agent") -> None:
        """The merge gate, as a durable merge operation (see ``merge.MergeOps``)."""
        if await contracts.recheck(self, task_id):   # T95: a consumed contract changed since this work started
            return
        await self.merger.merge(task_id, actor)

    # ==== pull requests (git.land = "pr") ======================================================
    def land_mode(self) -> str:
        return "pr" if str(self.config.get("git.land") or "merge") == "pr" else "merge"

    def _gh(self) -> Any:
        if self.github is None:
            self.github = GitHubCli(self.repo)
        return self.github

    async def poll_prs(self, force: bool = False) -> None:
        """Check open pull requests: merged ones finish their task; failing CI and review feedback go back
        to the session (or to the inbox)."""
        if self.land_mode() != "pr":
            return
        now = time.monotonic()
        if not force and now - self._last_pr_poll < float(self.config.get("pr.poll_s", 60) or 60):
            return
        self._last_pr_poll = now
        for t in self.store.tasks():
            if not t.pr_number or t.status not in (Status.PR_OPEN, Status.ERROR) or t.id in self.running \
                    or t.id in self.merger.resuming:
                continue
            key = f"pr_poll_failed:{t.id}"
            try:
                st = await asyncio.to_thread(self._gh().status, t.pr_number)
            except (GitHubError, OSError, ValueError) as e:
                # GitHub unreachable (or gh failing): tried again at the next poll. The first failure of a run of
                # them goes into the history; the rest only to live views (T10)
                first = not self.store.get_setting(key, False)
                if first:
                    self.store.set_setting(key, True)
                self.store.emit("warning", {"text": f"could not check PR #{t.pr_number}: {e}", "code": "gh_failed",
                                            "transient": merge.is_transient(e)}, task_id=t.id, persist=first)
                continue
            if self.store.get_setting(key, False):
                self.store.set_setting(key, False)
                self.store.emit("warning", {"text": f"PR #{t.pr_number} can be checked again", "code": "gh_recovered"},
                                task_id=t.id)
            await self._react_to_pr(t, st)

    async def poll_pr(self, number: int) -> str | None:
        """Check one pull request now (a workflow reacting to a PR event, G2). Returns the task it belongs to, or
        None if no open task landed as that pull request."""
        for t in self.store.tasks():
            if t.pr_number == number and t.status in (Status.PR_OPEN, Status.ERROR):
                st = await asyncio.to_thread(self._gh().status, number)
                await self._react_to_pr(t, st)
                return t.id
        return None

    async def _react_to_pr(self, t: Task, st: Any) -> None:
        if st.state == "MERGED":
            await self._pr_merged(t, getattr(st, "merge_commit", ""))
            return
        if st.state == "CLOSED":
            if t.status != Status.ERROR:
                self.merger.close_open(t.id, merge.OpState.FAILED_POLICY, f"pull request #{t.pr_number} was closed "
                                       "without merging", actor="user")
                self._fail(t.id, f"Pull request #{t.pr_number} was closed without merging. Reopen it on GitHub, "
                                 "or reject the task.", extra={"kind": "pr_closed", "url": t.pr_url}, actor="user")
            return
        if t.status != Status.PR_OPEN:
            return
        seen_key = f"pr_seen:{t.id}"
        seen = set(self.store.get_setting(seen_key, []))
        new = [f for f in st.feedback if f["id"] not in seen and f["body"]]
        if new:
            self.store.set_setting(seen_key, sorted(seen | {f["id"] for f in new}))
            text = "\n\n".join(f"- {f['author'] or 'someone'} ({f['kind']}{', ' + f['path'] if f['path'] else ''}):"
                               f" {f['body']}" for f in new)
            self.store.emit("pr", {"state": "feedback", "url": t.pr_url, "count": len(new)}, task_id=t.id)
            if str(self.config.get("pr.review_comments") or "agent") == "agent" and \
                    (t.session_id or self.feedback_without_session):
                self.merger.close_open(t.id, merge.OpState.FAILED_CHECKS, "the pull request got review feedback")
                await self._gate_failed(t.id, "pr_review", text, enforce_limit=False)
            else:
                self.store.add_inbox(t.id, InboxType.ERROR, {"kind": "pr_feedback", "reason": text, "url": t.pr_url})
            return
        if st.failed_checks and not st.checks_pending and st.head_sha != self.store.get_setting(f"pr_seen_sha:{t.id}", ""):
            self.store.set_setting(f"pr_seen_sha:{t.id}", st.head_sha)
            logs = []
            for c in st.failed_checks[:5]:
                log_ = await asyncio.to_thread(self._gh().failed_log, c["url"])
                logs.append(f"### {c['name']}\n{c['url']}\n{log_}".strip())
            text = "\n\n".join(logs)
            key = f"pr_ci_tries:{t.id}"
            tries = int(self.store.get_setting(key, 0))
            self.store.emit("pr", {"state": "ci_failed", "url": t.pr_url,
                                   "checks": [c["name"] for c in st.failed_checks]}, task_id=t.id)
            self.merger.close_open(t.id, merge.OpState.FAILED_CHECKS, f"CI failed on pull request #{t.pr_number}",
                                   actor="ci")
            if tries < int(self.config.get("pr.ci_retries", 2) or 0) and (t.session_id or self.feedback_without_session):
                self.store.set_setting(key, tries + 1)
                await self._gate_failed(t.id, "ci", text, enforce_limit=False)
            else:
                self._fail(t.id, f"CI is failing on pull request #{t.pr_number} after {tries} fix attempt(s):\n\n"
                                 f"{text[-6000:]}", extra={"kind": "pr_ci", "url": t.pr_url}, actor="ci")

    async def _pr_merged(self, t: Task, merge_commit: str = "") -> None:
        await self.merger.pr_merged(t, merge_commit)

    async def _gate_failed(self, task_id: str, stage: str, output: str, enforce_limit: bool = True) -> None:
        self._gate_failed_now(task_id, stage, output, enforce_limit)

    def _gate_failed_now(self, task_id: str, stage: str, output: str, enforce_limit: bool = True,
                         extra: dict[str, Any] | None = None) -> None:
        """Send a failed gate stage back to the session (a fix attempt) or, past the limit, to error. Synchronous,
        so a merge operation can close in the same transaction."""
        t = self.store.task(task_id)
        assert t is not None
        max_fix = int(self.config.get("gate.max_fix_attempts", 2))
        actor = _GATE_ACTORS.get(stage, "git")
        if stage == "merge" and "not on" in output:
            self._fail(task_id, f"cannot merge: {output}", actor="git")
            return
        if (enforce_limit and t.fix_attempts >= max_fix) or not (t.session_id or self.feedback_without_session):
            more = {"stage": stage, "files": _scope_files(output)} if stage == "scope" else None
            if extra:
                more = {"stage": stage, **(more or {}), **extra}
            self._fail(task_id, f"merge gate failed at {stage} after {t.fix_attempts} fix attempts:\n{output[-6000:]}",
                       extra=more, actor=actor)
            return
        how = {
            "rebase": ("Rebasing your branch onto main hit conflicts (the rebase was aborted). Run `git rebase main`, "
                       "resolve the conflicts, `git rebase --continue`"),
            "scope": ("Your branch changes files outside your write scope. Undo those changes (for example "
                      "`git checkout main -- <file>`, or `git rm` for new files). If one is genuinely needed, call "
                      "report_blocked and explain why, so the user can widen your scope"),
            "review": ("A reviewer read your change and asked for changes. Address each point (or, where you "
                       "disagree, say why in your complete_task summary)"),
            "ci": ("CI failed on your pull request. Fix the failures (the failing checks and their logs are "
                   "below)"),
            "pr_review": ("Your pull request got review feedback. Address it"),
            "push": ("Pushing your branch failed. Check the output below; if it needs the user, call "
                     "report_blocked"),
            "contract": ("The check of a contract you produce (its `check:` under produces:) failed on your "
                         "branch. Fix the contract file so the check passes"),
            "integration": ("Workgang's integration checks (project-level checks on main plus your change, run after "
                            "your own gate passed) failed; the details are below. Rebase onto the current main, fix "
                            "the failures"),
            "control_files": ("A person refused the changes your branch makes to control files (files that change what "
                              "later sessions, the merge gate or git may do)"),
            "acceptance": ("The task's required acceptance checks did not pass on the rebased candidate (a person's "
                           "verdict on a human check, or a command check's run by the gate). Fix what they report; "
                           "only the user can waive a check, so don't try to work around it"),
        }.get(stage, "The project checks failed after rebasing onto main. Fix the failures")
        label = {"review": "Reviewer's comments", "ci": "Failing checks",
                 "pr_review": "Feedback", "acceptance": "Acceptance checks", "control_files": "Their answer",
                 "contract": "Contract checks", "integration": "Integration checks"}.get(stage, "Output (tail)")
        msg = (f"Workgang's merge gate failed at stage '{stage}'. {how}, commit, then call complete_task again.\n\n"
               f"{label}:\n```\n{output[-6000:]}\n```")
        tier = self._maybe_escalate(t)
        self.store.set_status(task_id, Status.READY, fix_attempts=t.fix_attempts + 1, pending_message=msg, tier=tier,
                              actor=actor, code="gate_failed",
                              reason=f"merge gate failed at stage '{stage}'; fix attempt {t.fix_attempts + 1}")

    async def _finish(self, task_id: str, actor: str, reason: str) -> None:
        t = self.store.task(task_id)
        assert t is not None
        files: list[Path] = []
        approved: list[str] | None = None
        if t.kind == Kind.PLAN:
            got, approved = self._activate_drafts(task_id)
            files += got
        if notes := self.store.notes(task_id=task_id):
            shared = "\n".join(f"- [{n['kind']}] {n['text']}" for n in notes)
            if "Notes shared with other tasks:" not in t.outcome:
                self.store.update_task(task_id, outcome=f"{t.outcome.strip()}\n\nNotes shared with other tasks:\n{shared}")
        if t.status != Status.DONE:   # already done: a restart is repeating the finish steps
            self.store.set_status(task_id, Status.DONE, actor=actor, reason=reason)
        faults.point("finish.after_status_done")
        t = self.store.task(task_id)
        assert t is not None
        try:
            files.append(specs.write_task(self.repo, t))
        except OSError as e:   # disk full: the task is done; its spec (outcome) is written on a later tick (T10)
            self._spec_unwritten(task_id, e)
        await self._main_commit_async(files, f"workgang: {t.id} done — {t.title}", t.id)
        if approved is not None:
            await self._plan_approved(task_id, approved)
        faults.point("finish.after_spec_commit")
        if self.git.worktree_exists(task_id):
            if faults._armed:   # `git worktree remove` finished; the branch is not yet deleted
                faults.point("finish.during_worktree_removal", cwd=str(self.repo), settle=120,
                             argv=["git", "worktree", "remove", "--force", str(self.git.worktree_path(task_id))])
            await asyncio.to_thread(self.git.remove_worktree, task_id)
        elif self.git.run("rev-parse", "--verify", "--quiet", f"refs/heads/{self.git.branch(task_id)}",
                          check=False).returncode == 0:   # a crash during removal left the branch behind
            await asyncio.to_thread(self.git.remove_worktree, task_id)
        for g in self.store.grants(active_only=True, scope="task", scope_ref=task_id):
            self.store.revoke_grant(g.id, by="Workgang", actor="system", reason=f"{task_id} finished")
        self.poke()

    def _spec_unwritten(self, task_id: str, error: BaseException) -> None:
        """Remember a task whose spec file couldn't be written; ``tick`` retries it (``_write_pending_specs``)."""
        pending = list(self.store.get_setting("specs_unwritten", []))
        if task_id not in pending:
            self.store.set_setting("specs_unwritten", [*pending, task_id])
        self.store.emit("warning", {"text": f"could not write the spec file of {task_id}: {error}",
                                    "code": "spec_write_failed"}, task_id=task_id)

    async def _write_pending_specs(self) -> None:
        """Write and commit the spec files a full disk (or another write error) held back, once it allows."""
        pending = list(self.store.get_setting("specs_unwritten", []))
        done: list[str] = []
        files: list[Path] = []
        for tid in pending:
            t = self.store.task(tid)
            if t is None:
                done.append(tid)
                continue
            try:
                files.append(specs.write_task(self.repo, t))
            except OSError:
                break           # still failing: try again on the next tick
            done.append(tid)
        if files and not await self._main_commit_async(files, "workgang: spec files written after a write error"):
            return              # git still refuses (the disk is still full): try again on the next tick
        if done:
            self.store.set_setting("specs_unwritten", [x for x in pending if x not in done])
            for tid in done:
                if self.store.task(tid) is not None:
                    self.store.emit("reconcile", {"code": "spec_written"}, task_id=tid, actor="system",
                                    reason="spec file written after an earlier write error")

    # ==== commits on main ======================================================================
    def _record_commits(self, base: str, head: str, task_id: str | None, kind: str) -> None:
        areas = ledger.Areas(self.config)
        landed = time.time()
        for c in self.git.commits_between(base, head):
            self.store.add_commit({**c, "task_id": task_id, "kind": kind, "landed_at": landed,
                                   "areas": ledger.split_lines(c["files"], areas)})
        self.store.emit("ledger", {"task_id": task_id, "kind": kind}, persist=False)

    def _commit_main(self, paths: list[Path], message: str, task_id: str | None = None) -> bool:
        """Commit ``paths`` on main; False if git refused. A task's spec file that could not be committed (a full
        disk) is queued like one that could not be written, so a later tick commits it (T91)."""
        try:
            before = self.git.run("rev-parse", "--verify", "--quiet", self.git.main, check=False).stdout.strip()
            if self.git.commit_paths_on_main([p for p in paths], message):
                parent = self.git.run("rev-parse", "--verify", "--quiet", "HEAD~1", check=False).stdout.strip()
                if parent and parent != before:   # only an outside writer can move main under merge_lock
                    self.store.emit("warning", {"text": f"{self.git.main} moved from {before[:12]} to {parent[:12]} "
                                                        f"while Workgang committed '{message}'"}, task_id=task_id)
                if parent:
                    self._record_commits("HEAD~1", "HEAD", task_id, "workgang")
        except GitError as e:
            self.warnings.append(f"could not commit spec files: {e}")
            self.store.emit("warning", {"text": str(e)}, persist=False)
            if task_id and _DISK_FULL.search(str(e)) and any(p.name == f"{task_id}.md" for p in paths):
                self._spec_unwritten(task_id, e)
            return False
        return True

    async def _main_commit_async(self, paths: list[Path], message: str, task_id: str | None = None) -> bool:
        async with self.merge_lock:
            return await asyncio.to_thread(self._commit_main, paths, message, task_id)

    # ==== human responses ======================================================================
    def propagation_targets(self, item_id: int, apply_to: list[int]) -> list[Any]:
        """Validate "answer once, apply to selected items": every id must be an open question in
        ``item_id``'s link group, and ``item_id`` itself a question. Nothing is chosen for the user:
        only the ids given are returned. Approvals, permissions, external data and failures never
        propagate, because each of those is a consequential, per-task decision."""
        item = self.store.inbox_item(item_id)
        if item is None or not item.open:
            raise ValueError("no such open inbox item")
        ids = sorted({int(i) for i in apply_to} - {item_id})
        if not ids:
            return []
        if item.type != InboxType.QUESTION:
            raise ValueError("only answers to questions can be applied to other items")
        linked = {i.id: i for i in self.store.linked_inbox(item_id, open_only=True)}
        out = []
        for i in ids:
            other = linked.get(i)
            if other is None:
                raise ValueError(f"inbox item #{i} is not an open item linked with #{item_id}")
            if other.type != InboxType.QUESTION:
                raise ValueError(f"inbox item #{i} is not a question; answer it on its own")
            out.append(other)
        return out

    def _propagated_response(self, source: Any, target: Any, response: dict[str, Any]) -> dict[str, Any]:
        """The answer to ``source`` as a response to ``target``: answers carried over to questions with
        the same wording, and the whole original answer as the user's note, marked as applied."""
        src_qs = source.payload.get("questions", [])
        by_text = {" ".join(str(q.get("question", "")).lower().split()): q for q in src_qs}
        answers: dict[str, Any] = {}
        for q in target.payload.get("questions", []):
            sq = by_text.get(" ".join(str(q.get("question", "")).lower().split()))
            a = answer_of(sq, response) if sq else None
            if a is not None:
                answers[q["id"]] = a
        src_task = self.store.task(source.task_id)
        label = f"{source.task_id} · {src_task.title}" if src_task else source.task_id
        note = (f"Answer to linked inbox item #{source.id} ({label}), applied here at the user's choice:\n"
                + format_answers(src_qs, response))
        return {"answers": answers, "text": note, "propagated_from": source.id}

    async def respond(self, item_id: int, response: dict[str, Any], apply_to: list[int] | None = None,
                      standing: str = "", actor: str = "user") -> dict[str, Any]:
        """Act on the user's answer to an inbox item. ``apply_to``: open question items linked with it
        that the user explicitly selected to receive the same answer (each gets its own decision-log
        entry). ``standing``: text to append to ``context/standing.md`` as standing guidance. ``actor`` is who
        answers: anything but ``user`` (an agent relaying through MCP) may not decide human checks or waive."""
        targets = self.propagation_targets(item_id, apply_to or [])
        source = self.store.inbox_item(item_id)
        assert source is not None
        if targets and not (str(response.get("text", "")).strip()
                            or any(answer_of(q, response) is not None for q in source.payload.get("questions", []))):
            raise ValueError("nothing to apply: the answer is empty")
        if standing.strip() and source.type != InboxType.QUESTION:
            raise ValueError("only answers to questions can be saved as standing guidance")
        await self._respond_one(item_id, response, actor)
        applied, skipped = [], []
        for other in targets:
            try:
                await self._respond_one(other.id, self._propagated_response(source, other, response))
                applied.append(other.id)
            except ValueError:            # answered meanwhile, e.g. by the session's own timeout
                skipped.append(other.id)
        if applied:
            self.store.emit("inbox_propagated", {"item": item_id, "applied": applied, "skipped": skipped},
                            task_id=source.task_id)
        saved = False
        if standing.strip():
            t = self.store.task(source.task_id)
            assert t is not None
            await self._main_commit_async([ctxmod.append_standing(self.repo, t, standing)],
                                          f"workgang: standing guidance from {t.id}")
            saved = True
        return {"ok": True, "applied": applied, "skipped": skipped, "standing": saved}

    async def _respond_one(self, item_id: int, response: dict[str, Any], actor: str = "user") -> None:
        item = self.store.inbox_item(item_id)
        if item is None or not item.open:
            raise ValueError("no such open inbox item")
        t = self.store.task(item.task_id)
        assert t is not None
        if item.type == InboxType.CHECK:
            await self._check_verdict(t, item, response, actor)
            self.poke()
            return
        if item.type == InboxType.REVIEW and item.payload.get("kind") == contracts.CHANGE_KIND:
            await contracts.decide(self, t, item, response, actor)
            self.poke()
            return
        if item.type == InboxType.REVIEW and item.payload.get("kind") == contracts.STALE_KIND:
            await contracts.acknowledge(self, t, item, response, actor)
            self.poke()
            return
        if item.payload.get("kind") in integration.INBOX_KINDS:   # T19: red main, or a failed batch in "ask" mode
            await self.integrator.respond(item, response, actor)
            self.poke()
            return
        if item.type == InboxType.ERROR and item.payload.get("kind") in ("rate_limit", "auth") and \
                str(response.get("action", "retry")) == "retry":
            await self._resume_parked(item, response)
            self.poke()
            return
        if item.type == InboxType.ERROR and item.payload.get("kind") == "auth":
            self.store.set_setting("auth_failed", None)   # rejected or cancelled: don't hold every other task
        if item.type == InboxType.ERROR and str(response.get("action", "")) == "waive":
            await self._waive_from_error(t, item, response, actor)
            self.poke()
            return
        fut = self.live_waits.get(item_id)
        if item.type == InboxType.QUESTION and fut is not None and not fut.done():
            # the session is still waiting: hand the answer straight back, no restart
            self.store.resolve_inbox(item_id, {**response, "live": True})
            text = format_answers(item.payload.get("questions", []), response)
            await self._main_commit_async([ctxmod.append_decision(self.repo, t, text)],
                                          f"workgang: answers for {t.id}")
            fut.set_result(response)
            self.store.emit("user_answer", {"text": text, "live": True}, task_id=t.id)
            return
        plan = self._permission_plan(t, item, response, actor) if item.type == InboxType.PERMISSION else None
        decisions = self._draft_decisions(t, response) if item.type == InboxType.REVIEW else None
        if decisions is not None and (decisions.rejected or decisions.edits):
            self._require_person(actor, "reject or edit proposed tasks")
        overridden = self._plan_lint_gate(t, response, actor, decisions) if item.type == InboxType.REVIEW else None
        self.store.resolve_inbox(item_id, response)
        typ = item.type
        if typ == InboxType.QUESTION:
            await self._answer_questions(t, item.payload, response)
        elif typ == InboxType.REVIEW:
            override = self._log_lint_override(t, overridden, response) if overridden else ""
            await self._review_verdict(t, item.payload, response, override, decisions)
        elif typ == InboxType.PERMISSION:
            assert plan is not None
            self._permission_decision(t, item, plan)
        elif typ == InboxType.EXTERNAL:
            note = str(response.get("note", "")).strip() or "Resolved by user."
            self.store.update_task(t.id, outcome=note)
            await self._finish(t.id, "user", "the user resolved the external task")
        elif typ == InboxType.ERROR:
            await self.task_action(t.id, str(response.get("action", "retry")), str(response.get("text", "")))
        self.poke()

    # ==== human acceptance checks and waivers (T16) ===========================================
    def _person(self, by: Any) -> str:
        """Who answered: the name given, else git's user.name in the repository, else "the user"."""
        name = str(by or "").strip()
        if not name:
            name = self.git.run("config", "user.name", check=False).stdout.strip()
        return (name or "the user")[:100]

    @staticmethod
    def _require_person(actor: str, what: str) -> None:
        if actor != "user":
            raise ValueError(f"only a person can {what}: answer it in the Workgang inbox, the API or the CLI, "
                             "not through an agent")

    async def _check_verdict(self, t: Task, item: Any, response: dict[str, Any], actor: str) -> None:
        """A person's answer to a ``check`` inbox item: ``verdict`` pass, fail or waive (``reason`` mandatory)."""
        verdict = str(response.get("verdict", "")).strip().lower()
        note = str(response.get("text") or response.get("note") or "").strip()
        reason = str(response.get("reason") or "").strip() or (note if verdict == "waive" else "")
        if verdict not in ("pass", "fail", "waive"):
            raise ValueError("answer a human check with verdict 'pass', 'fail' or 'waive'")
        self._require_person(actor, "confirm, fail or waive an acceptance check")
        payload = item.payload
        if payload.get("kind") == merge.CONTROL_KIND:
            await self._control_verdict(t, item, verdict, note, response)
            return
        check = next((c for c in t.acceptance if c["id"] == payload.get("check_id")), None)
        if check is None:
            self.store.resolve_inbox(item.id, {"closed": "the check no longer exists"})
            await self.merger.checks_resolved(t.id)
            raise ValueError(f"{t.id} no longer has a check '{payload.get('check_id')}'")
        if verdict == "waive":
            if not reason:
                raise ValueError("a waiver needs a reason")
            await self.waive_check(t.id, check["id"], reason, by=response.get("by"), actor=actor)   # closes the item
            return
        by = self._person(response.get("by"))
        op = self.store.open_merge_op(t.id)
        sha = (op or {}).get("validated_sha") or str(payload.get("candidate", ""))
        self.store.resolve_inbox(item.id, {**response, "verdict": verdict, "by": by})
        evidence.record_human(self.store, t, check, evidence.PASSED if verdict == "pass" else evidence.FAILED,
                              sha=sha, op_id=str(payload.get("op_id", "")), by=by, note=note,
                              version=str(payload.get("check_version", "")))
        if verdict == "pass":
            await self.merger.checks_resolved(t.id)
            return
        text = (f"{by} failed the human check '{check['id']}' ({check['description']})"
                + (f":\n\n{note}" if note else "."))
        await self.merger.human_failed(t.id, check["id"], text)

    async def _control_verdict(self, t: Task, item: Any, verdict: str, note: str, response: dict[str, Any]) -> None:
        """A person's answer to a control file approval (T120): ``pass`` approves exactly the changes the item showed
        (an evidence row bound to their digest) and the merge carries on; ``fail`` refuses them and sends the task
        back for a fix. There is nothing to waive: approving is the waiver. The verdict is an evidence row and a
        ``control_files`` event; it isn't committed to decisions.md, which would move main and re-run the gate."""
        if verdict == "waive":
            raise ValueError("changes to control files can't be waived: approve them (verdict 'pass') or refuse them "
                             "(verdict 'fail')")
        by = self._person(response.get("by"))
        payload = item.payload
        op = self.store.open_merge_op(t.id)
        sha = (op or {}).get("validated_sha") or str(payload.get("candidate", ""))
        files = [str(f) for f in payload.get("files") or []]
        self.store.resolve_inbox(item.id, {**response, "verdict": verdict, "by": by})
        check = {"id": merge.CONTROL_CHECK, "kind": merge.CONTROL_KIND, "required": True}
        evidence.record_human(self.store, t, check, evidence.PASSED if verdict == "pass" else evidence.FAILED,
                              sha=sha, op_id=str(payload.get("op_id", "")), by=by,
                              note=note, version=str(payload.get("check_version", "")))
        word = "approved" if verdict == "pass" else "refused"
        self.store.emit("control_files", {"verdict": word, "files": files, "by": by,
                                          "version": str(payload.get("check_version", ""))},
                        task_id=t.id, actor="user", op_id=(op or {}).get("id", ""), commit_sha=sha,
                        reason=f"{by} {word} the changes to control files: {', '.join(files)}"[:300])
        if verdict == "pass":
            await self.merger.checks_resolved(t.id)
            return
        text = (f"{by} refused your changes to control files ({', '.join(files)})"
                + (f":\n\n{note}" if note else ".") + "\n\nThese files change what later sessions, the merge gate or "
                "git may do. Undo those changes (for example `git checkout main -- <file>`) unless the task needs "
                "them; if it does, explain why in your complete_task summary.")
        await self.merger.human_failed(t.id, merge.CONTROL_CHECK, text, stage="control_files")

    async def waive_check(self, task_id: str, check_id: str, reason: str, by: Any = "",
                          actor: str = "user") -> dict[str, Any]:
        """Waive one acceptance check of a task (decision T13): only a person, with a reason. The waiver is an
        evidence row bound to (task, check id, check version), so it survives rebases but not an edit of the check;
        it is logged to decisions.md and as a ``waiver`` event. A merge waiting on the check carries on."""
        self._require_person(actor, "waive an acceptance check")
        reason = str(reason or "").strip()
        if not reason:
            raise ValueError("a waiver needs a reason")
        t = self.store.task(task_id)
        if t is None:
            raise KeyError(task_id)
        check = next((c for c in t.acceptance if c["id"] == check_id), None)
        if check is None:
            raise ValueError(f"{task_id} has no acceptance check '{check_id}'")
        if check["kind"] == "review":
            raise ValueError(f"'{check_id}' is a review check: advisory only, so there is nothing to waive")
        state = next(s for s in evidence.status(self.store, t, self.evidence_head(task_id)) if s["id"] == check_id)
        if state["waiver_id"]:
            raise ValueError(f"'{check_id}' is already waived at its current version")
        who = self._person(by)
        op = self.store.open_merge_op(task_id)
        sha = (op or {}).get("validated_sha") or self.evidence_head(task_id)
        row = evidence.record_waiver(self.store, t, check, sha=sha, by=who, reason=reason)
        self.store.emit("waiver", {"check_id": check_id, "check_version": row["check_version"], "kind": check["kind"],
                                   "by": who, "reason": reason[:2000], "evidence_id": row["id"]},
                        task_id=task_id, actor="user", op_id=(op or {}).get("id", ""), commit_sha=sha,
                        reason=f"{who} waived acceptance check {check_id}: {reason}"[:300])
        text = (f"Waived acceptance check `{check_id}` ({check['kind']}, version {row['check_version'][:12]}) "
                f"by {who}. Reason: {reason}")
        await self._main_commit_async([ctxmod.append_decision(self.repo, t, text)],
                                      f"workgang: {t.id} waived check {check_id}", t.id)
        for it in self.store.inbox(task_id=task_id):
            if it.type == InboxType.CHECK and it.payload.get("check_id") == check_id:
                self.store.resolve_inbox(it.id, {"verdict": "waive", "reason": reason, "by": who})
        await self.merger.checks_resolved(task_id)
        self.poke()
        return row

    async def _waive_from_error(self, t: Task, item: Any, response: dict[str, Any], actor: str) -> None:
        """An error item for failed acceptance checks answered with ``{"action": "waive", "reason", "checks"?}``:
        waive the listed (default: all failed) checks, then run the merge gate again."""
        self._require_person(actor, "waive an acceptance check")
        reason = str(response.get("reason") or response.get("text") or "").strip()
        if not reason:
            raise ValueError("a waiver needs a reason")
        ids = [str(c) for c in (response.get("checks") or item.payload.get("checks") or [])]
        if not ids:
            raise ValueError("name the checks to waive")
        for cid in ids:
            await self.waive_check(t.id, cid, reason, by=response.get("by"), actor=actor)
        self.store.resolve_inbox(item.id, {**response, "action": "waive"})
        t2 = self.store.task(t.id)
        if t2 is not None and t2.status == Status.ERROR and self.git.worktree_exists(t.id):
            self.store.close_inbox_for(t.id, "checks waived")
            self.store.set_status(t.id, Status.MERGING, error="", actor="user",
                                  reason="the user waived the failing acceptance check(s); retrying the merge")
            self._track(asyncio.create_task(self._merge(t.id, "user"), name=f"merge-waived-{t.id}"))

    async def _answer_questions(self, t: Task, payload: dict[str, Any], response: dict[str, Any]) -> None:
        text = format_answers(payload.get("questions", []), response)
        await self._main_commit_async([ctxmod.append_decision(self.repo, t, text)], f"workgang: answers for {t.id}")
        self.store.set_status(t.id, Status.READY, pending_message=f"The user answered:\n\n{text}", actor="user",
                              reason="the user answered the agent's questions")

    async def _review_verdict(self, t: Task, payload: dict[str, Any], response: dict[str, Any],
                              override: str = "", decisions: DraftDecisions | None = None) -> None:
        verdict = str(response.get("verdict", "approve"))
        comments = self.store.comments(t.id, open_only=True)
        general = str(response.get("text", "")).strip()
        notes = "\n".join(f"- On “{c['quote'][:200]}”: {c['body']}" if c["quote"] else f"- {c['body']}" for c in comments)
        if general:
            notes = (notes + "\n" if notes else "") + f"- {general}"
        self.store.resolve_comments(t.id)
        if verdict == "approve":
            summary = (payload.get("summary") or f"Approved {payload.get('path', '')}").strip()
            if notes:
                summary += f"\n\nReviewer notes:\n{notes}"
            if override:
                summary += f"\n\n{override}"
            if decisions is not None and (decisions.rejected or decisions.edits):
                self._apply_draft_decisions(t, decisions)
                if decisions.rejected:
                    summary += "\n\nRejected proposed tasks: " + "; ".join(
                        f"{tid} ({self._task_title(tid)})" + (f": {why}" if why else "")
                        for tid, why in decisions.rejected.items())
                if decisions.edits:
                    summary += "\n\nEdited before approval: " + ", ".join(decisions.edits)
            await self._main_commit_async(
                [ctxmod.append_decision(self.repo, t, f"Approved `{payload.get('path', '')}`. {summary}")],
                f"workgang: {t.id} approved")
            self.store.set_status(t.id, Status.MERGING, outcome=summary, actor="user",
                                  reason="the user approved the review")
            if self.git.worktree_exists(t.id):
                await self._merge(t.id, "user")
            else:
                await self._finish(t.id, "user", "the user approved the review")
        elif verdict == "reject":
            await self.task_action(t.id, "reject")
        else:
            self.store.set_status(t.id, Status.READY, actor="user", reason="the user requested changes", pending_message=(
                f"The user requested changes to `{payload.get('path', '')}`:\n\n{notes or '(no specific comments)'}\n\n"
                "Revise, then call request_review again."))

    PERMISSION_DECISIONS = ("once", "always", "deny", "widen")

    def _permission_plan(self, t: Task, item: Any, response: dict[str, Any], actor: str) -> dict[str, Any]:
        """Check an answer to a permission request before anything changes: the decision, that a person gave
        any approval (an agent may only deny), and the grant it would create."""
        payload = item.payload
        decision = str(response.get("decision", "once"))
        if decision not in self.PERMISSION_DECISIONS:
            raise ValueError(f"decision must be one of {', '.join(self.PERMISSION_DECISIONS)}")
        if decision == "widen" and not payload.get("scope"):
            raise ValueError("'widen' answers a write-scope request; use 'once' or 'always'")
        if decision != "deny":
            self._require_person(actor, "approve a permission request")
        plan: dict[str, Any] = {"decision": decision, "by": response.get("by", ""), "actor": actor}
        if decision == "deny" or payload.get("scope"):
            plan["pattern"] = str(response.get("pattern") or "")
            return plan
        expires_at = permissions.expiry_from(response)
        if decision == "once":
            cwd = str(payload.get("cwd") or self.git.worktree_path(t.id))
            tool, args = str(payload.get("tool", "")), payload.get("input") or {}
            action = str(payload.get("action") or permissions.canonical_action(tool, args, Path(cwd)))
            plan["grant"] = dict(once=True, tool=tool, action=action, cwd=cwd,
                                 pattern=str(payload.get("describe") or action), scope="task", scope_ref=t.id,
                                 expires_at=expires_at)
            return plan
        # "always" without a scope covers this task only (T122, security finding M1): one click shouldn't turn a
        # suggestion the session could steer into a grant for every task of the kind. Wider scopes are asked for.
        scope = str(response.get("scope") or "task")
        if scope not in permissions.GRANT_SCOPES:
            raise ValueError(f"scope must be one of {', '.join(permissions.GRANT_SCOPES)}")
        pattern = permissions.validate_pattern(str(response.get("pattern") or payload.get("suggest")
                                                   or payload.get("describe") or ""))
        # A project grant covers every task of this kind unless the answer says otherwise ("kind": "" for every kind).
        kind = str(response["kind"]) if "kind" in response else (str(t.kind) if scope == "project" else "")
        plan["grant"] = dict(once=False, pattern=pattern, scope=scope,
                             scope_ref={"task": t.id, "plan": t.plan_id}.get(scope, ""), kind=kind,
                             expires_at=expires_at)
        return plan

    def _permission_decision(self, t: Task, item: Any, plan: dict[str, Any]) -> None:
        payload, decision, actor = item.payload, plan["decision"], plan["actor"]
        event = {"item": item.id, "decision": decision, "describe": payload.get("describe"),
                 "command": payload.get("command"), "cwd": payload.get("cwd"), "reason": payload.get("reason")}
        if payload.get("scope") and decision in ("once", "widen"):
            path = str(payload.get("path", ""))
            if decision == "widen":
                pattern = str(plan.get("pattern") or payload.get("suggest_scope") or path)
                self.widen_scope(t.id, [pattern])
                granted = f"your write scope now includes `{pattern}`"
            else:
                key = f"scope_extra:{t.id}"
                self.store.set_setting(key, sorted({*self.store.get_setting(key, []), path}))
                granted = f"you may write `{path}`"
            self.store.emit("permission_decision", {**event, "path": path}, task_id=t.id, actor=actor,
                            reason=f"the user approved a write outside the scope ({decision})")
            self.store.set_status(t.id, Status.READY, actor="user", reason="the user approved a write outside the scope",
                                  pending_message=(
                f"The user approved a write outside your scope: {granted}. Retry it and continue."))
            return
        if decision == "deny":
            self.store.emit("permission_decision", event, task_id=t.id, actor=actor,
                            reason=f"denied {payload.get('describe')}")
            self.store.set_status(t.id, Status.READY, actor=actor, reason="the user denied a permission",
                                  pending_message=(
                f"The user denied permission for `{payload.get('describe')}`. Find another way, or call report_blocked."))
            return
        g = self.grant_permission(**plan["grant"], by=plan["by"], actor=actor, task_id=t.id, inbox_id=item.id)
        self.store.emit("permission_decision", {**event, "grant_id": g.id}, task_id=t.id, actor=actor,
                        reason=f"granted {'one use of ' if g.once else ''}{g.pattern}")
        if g.once:
            what = f"Permission granted once for exactly `{payload.get('describe')}`"
        else:
            where = {"task": "this task", "plan": f"plan {g.scope_ref}",
                     "project": f"every {g.kind} task" if g.kind else "every task"}[g.scope]
            what = f"Permission granted for `{g.pattern}` ({where})"
        self.store.set_status(t.id, Status.READY, actor="user", reason=f"the user granted a permission ({decision})",
                              pending_message=f"{what}. Retry it and continue.")

    # ==== manual task actions ==================================================================
    async def task_action(self, task_id: str, action: str, text: str = "") -> Task:
        t = self.store.task(task_id)
        if t is None:
            raise KeyError(task_id)
        if action in ("retry", "restart") and t.status in (Status.REJECTED, Status.CANCELLED):
            # a rejected or cancelled task runs again only when someone reopens it (review section 7)
            raise ValueError(f"{task_id} is {t.status}; reopen it to run it again")
        if action == "retry":
            if t.id in self.running:
                raise ValueError("task is running")
            msg = (f"The previous attempt failed with: {t.error[-3000:]}\n\n{text}\n\nContinue the task." if t.session_id
                   else "")
            self.store.close_inbox_for(task_id, "retry")
            self.store.set_status(task_id, Status.READY, pending_message=msg.strip(), error="", actor="user",
                                  reason="the user retried the task")
        elif action == "restart":   # fresh session, keep the worktree
            self.store.close_inbox_for(task_id, "restart")
            self.store.set_status(task_id, Status.READY, session_id=None, pending_message="", error="", fix_attempts=0,
                                  tier=0, actor="user", reason="the user restarted the task with a fresh session")
        elif action in ("reject", "cancel"):
            got = "none"
            if action == "cancel" and t.status in (Status.MERGING, Status.PR_OPEN):
                got = self.merger.request_cancel(task_id, CANCEL_USER)
            elif action == "reject" and t.status == Status.PR_OPEN:
                self.merger.close_open(task_id, merge.OpState.ABORTED, "the user rejected the task", actor="user")
            if got == "requested":   # honoured by the merge operation at its next step boundary
                self.poke()
                t2 = self.store.task(task_id)
                assert t2 is not None
                return t2
            if got == "too_late":
                raise ValueError(f"too late to cancel {task_id}: its commit has already landed on {self.git.main}")
            await self._stop_run(task_id)
            self.store.close_inbox_for(task_id, action)
            if t.kind == Kind.PLAN:
                self._reject_drafts(task_id)
            if self.store.task(task_id).status != (Status.REJECTED if action == "reject" else Status.CANCELLED):
                self.store.set_status(task_id, Status.REJECTED if action == "reject" else Status.CANCELLED,
                                      taken_over=False, actor="user", reason=f"the user chose {action}"
                                      + (f": {text}" if text else ""))
            # the branch goes too when the worktree is already gone (deleted by hand): else a reopened task would
            # start again from the cancelled work
            if self.git.worktree_exists(task_id) or self.git.has_branch(task_id):
                await asyncio.to_thread(self.git.remove_worktree, task_id)
            if t.status == Status.PR_OPEN and t.pr_number:
                await self._abandon_pr(t, action)
            self._flag_dependants(task_id)
        elif action == "message":   # send a free-text message (live chat) to the session
            if not text:
                raise ValueError("empty message")
            if t.status == Status.RUNNING and t.id in self.mailboxes:
                self.send_message(task_id, text)
                return t
            if t.status == Status.NEEDS_INPUT:
                for it in self.store.inbox(task_id=task_id):
                    self.store.resolve_inbox(it.id, {"text": text, "via": "chat"})
            if t.status not in (Status.NEEDS_INPUT, Status.ERROR, Status.READY):
                raise ValueError(f"cannot message a task that is {t.status}")
            self.store.emit("user_message", {"text": text}, task_id=task_id)
            self.store.set_status(task_id, Status.READY, pending_message=text, error="", actor="user",
                                  reason="the user sent a message")
        elif action == "resolve":   # external data arrived
            if t.status != Status.WAITING_EXTERNAL:
                raise ValueError("task is not waiting for external data")
            self.store.close_inbox_for(task_id, "resolved")
            self.store.update_task(task_id, outcome=text or "Resolved by user.")
            await self._finish(task_id, "user", "the user resolved the external task")
        elif action == "widen":   # add patterns (text, newline/comma separated) to the write scope
            self.widen_scope(task_id, scopes.normalise_patterns(text))
            if t.status == Status.ERROR and self.git.worktree_exists(task_id):
                self.store.close_inbox_for(task_id, "scope widened")
                self.store.set_status(task_id, Status.MERGING, error="", actor="user",
                                      reason="the user widened the write scope; retrying the merge")
                await self._merge(task_id, "user")
        elif action == "reopen":
            if not specs.task_path(self.repo, t.plan_id, task_id).exists():   # e.g. a draft rejected in its review
                self._commit_main([specs.write_task(self.repo, t)], f"workgang: reopen task {task_id}", task_id)
            self.store.set_status(task_id, Status.READY, session_id=None, outcome="", fix_attempts=0, tier=0,
                                  pr_number=0, pr_url="", actor="user", reason="the user reopened the task")
        else:
            raise ValueError(f"unknown action {action}")
        self.poke()
        t2 = self.store.task(task_id)
        assert t2 is not None
        return t2

    async def _abandon_pr(self, t: Task, action: str) -> None:
        """A task cancelled or rejected with its pull request open: delete the pushed branch, which closes the pull
        request on GitHub, so that nobody merges work Workgang has given up on (T9). Best effort."""
        if not self.config.get("pr.delete_branch", True):
            self.store.emit("warning", {"text": f"pull request #{t.pr_number} is still open: close it by hand "
                                                f"(pr.delete_branch is off)"}, task_id=t.id)
            return
        remote = str(self.config.get("git.remote", "origin"))
        try:
            await asyncio.to_thread(self.git.delete_remote_branch, t.id, remote)
        except GitError as e:
            self.store.emit("warning", {"text": f"could not delete the branch of pull request #{t.pr_number}: {e}"},
                            task_id=t.id)
            return
        self.store.emit("pr", {"state": "abandoned", "url": t.pr_url, "number": t.pr_number,
                               "reason": f"the user chose {action}"}, task_id=t.id, actor="user")

    def _flag_dependants(self, task_id: str) -> None:
        deps = dag.dependants(self.store.tasks()).get(task_id, [])
        for d in deps:
            self.store.emit("warning", {"text": f"{d} depends on {task_id}, which was rejected; re-plan or edit its dependencies"},
                            task_id=d)

    async def _stop_run(self, task_id: str, by: str = "user") -> None:
        run = self.running.pop(task_id, None)
        if run:
            self._stop_by[task_id] = by     # recorded as the session's interrupted event
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
            self._stop_by.pop(task_id, None)

    # ==== take over ============================================================================
    async def takeover_start(self, task_id: str) -> dict[str, Any]:
        t = self.store.task(task_id)
        if t is None:
            raise KeyError(task_id)
        if t.status in TERMINAL:
            raise ValueError("task is finished")
        if t.status == Status.MERGING:   # a merge in flight stops at its next step boundary, before the swap
            self.merger.request_cancel(task_id, CANCEL_TAKEOVER)
        await self._stop_run(task_id, by="takeover")
        t = self.store.task(task_id)
        assert t is not None
        cwd = await asyncio.to_thread(self.git.create_worktree, task_id)
        if t.status in (Status.RUNNING, Status.READY, Status.BLOCKED):
            new = Status.NEEDS_INPUT if t.status == Status.RUNNING else t.status
            self.store.set_status(task_id, new, taken_over=True, actor="user",
                                  reason="the user took over the session")
        else:
            self.store.update_task(task_id, taken_over=True)
        self.store.emit("takeover", {"state": "start"}, task_id=task_id)
        return {"cwd": str(cwd), "session_id": t.session_id}

    async def takeover_end(self, task_id: str, action: str, text: str = "") -> Task:
        t = self.store.task(task_id)
        if t is None:
            raise KeyError(task_id)
        self.store.update_task(task_id, taken_over=False)
        self.store.emit("takeover", {"state": "end", "action": action}, task_id=task_id)
        if action == "done":
            self.store.close_inbox_for(task_id, "done interactively")
            if t.status != Status.RUNNING:
                self.store.set_status(task_id, Status.RUNNING, actor="user",
                                      reason="the user finished the task interactively")
            await self.complete(task_id, text or "Completed interactively by the user.", actor="user")
        elif action == "error":
            self._fail(task_id, text or "Marked as error after take-over.", actor="user")
        else:
            self.store.close_inbox_for(task_id, "resumed")
            msg = ("The user worked in this session interactively. Review the current state of the worktree "
                   "and continue the task." + (f"\n\nNote from the user: {text}" if text else ""))
            if t.status not in (Status.READY,):
                self.store.set_status(task_id, Status.READY, pending_message=msg, actor="user",
                                      reason="the user handed the session back")
            else:
                self.store.update_task(task_id, pending_message=msg)
        self.poke()
        t2 = self.store.task(task_id)
        assert t2 is not None
        return t2

    # ==== rollback =============================================================================
    async def rollback(self, task_id: str, actor: str = "user") -> list[str]:
        """Move main back to just before task_id landed and reopen it and every task landed after it. A persisted
        merge operation of kind ``rollback`` (``MergeOps.rollback``): a compare-and-swap on main plus ``read-tree``
        in the primary checkout, refused if uncommitted edits there touch a path it would change."""
        return await self.merger.rollback(task_id, actor)

    # ==== views ================================================================================
    def snapshot(self) -> dict[str, Any]:
        tasks = self.store.tasks()
        by_id = {t.id: t for t in tasks}
        cp = dag.critical_path_lengths(tasks)
        down = dag.downstream_counts(tasks)
        plans = self.store.plans()
        goals = []
        for g in self.store.goals():
            gtasks = [t for t in tasks if any(p.id == t.plan_id and p.goal_id == g.id for p in plans)]
            goals.append({**g.to_dict(), "progress": dag.progress(gtasks)})
        live_tasks = {i.task_id for i in self.store.inbox() if i.payload.get("live") and i.id in self.live_waits}
        sch = self.schedule()
        out_tasks = []
        for t in tasks:
            d = t.to_dict()
            d["critical_path"] = cp.get(t.id, 0)
            d["unblocks"] = down.get(t.id, 0)
            d["blocked_by_rejected"] = dag.blocked_by_rejection(t, by_id, self._on_main)
            d["is_running"] = t.id in self.running
            d["live_question"] = t.id in live_tasks
            d["effective_scope"] = self.effective_scope(t)
            d["scope_inherited"] = bool(d["effective_scope"]) and not t.scope
            d["effective_model"], d["effective_effort"] = self.model_for(t)
            d["schedule_reason"] = sch.reasons.get(t.id)
            out_tasks.append(d)
        return {
            "repo": str(self.repo), "mode": str(self.mode), "max_parallel": self.max_parallel,
            "running": sorted(self.running), "capacity": sch.capacity,
            "reason_rules": REASON_RULES,
            "paused_until": self.paused_until, "spend_today": self.store.spend_today(),
            "spend_total": self.store.spend_total(), "warnings": self.warnings,
            "handoff_context_tokens": int(self.config.get("context.handoff_context_tokens", 0) or 0),
            "goals": goals, "plans": [p.to_dict() for p in plans], "tasks": out_tasks,
            "progress": dag.progress(tasks), "inbox_count": len(self.store.inbox()),
            "scoped_gates": self.config.get("gate.scoped") or [],
            "caps": self.caps_status(self.mode) if self.mode != Mode.PAUSED else None,
            "config": {"gate": self.config.get("gate.commands"), "auth": self.config.get("claude.auth"),
                       "auth_label": auth.describe(self.config), "tracks_cost": auth.tracks_cost(self.config),
                       "daily_budget_usd": self.config.get("limits.daily_budget_usd"),
                       "runner": default_backend_name(self.config), "land": self.land_mode(),
                       "reviewer": bool(self.config.get("gate.reviewer")),
                       "agents": sorted(k for k, v in (self.config.get("agents") or {}).items() if isinstance(v, dict)),
                       "tiers": list(self.config.get("models.tiers") or []),
                       "notify": self.notifier.enabled()},
        }

    def ledger_summary(self) -> dict[str, Any]:
        out = ledger.summary(self.store, ledger.Areas(self.config))
        out["caps"] = {m: self.caps_status(m) for m in ("attended", "unattended")}
        out["session_budget_usd"] = self.session_budget_usd
        out["task_budget_usd"] = float(self.config.get("limits.task_budget_usd") or 0)
        out["daily_budget_usd"] = float(self.config.get("limits.daily_budget_usd") or 0)
        out["daily"] = self.daily_status()
        out["limits"] = {f"{scope}_max_{dim}": self._limit(f"{scope}_max_{dim}")
                         for scope in ("session", "task", "daily") for dim in ("minutes", "turns", "tokens")}
        out["limits"]["daily_max_tasks"] = self._limit("daily_max_tasks")
        return out

    def ledger_commits(self, limit: int = 300) -> list[dict[str, Any]]:
        """Commits on main, newest first, with a task's commits from one merge grouped together."""
        tasks = {t.id: t for t in self.store.tasks()}
        entries: list[dict[str, Any]] = []
        for c in self.store.commits(limit=limit):
            last = entries[-1] if entries else None
            if (c["kind"] in ("task", "rolled_back") and last and last["type"] == "merge"
                    and last["task_id"] == c["task_id"] and last["landed_at"] == c["landed_at"]
                    and last["kind"] == c["kind"]):
                last["commits"].append(c)
                continue
            if c["kind"] in ("task", "rolled_back"):
                t = tasks.get(c["task_id"] or "")
                entries.append({"type": "merge", "kind": c["kind"], "task_id": c["task_id"],
                                "title": t.title if t else "", "cost_usd": t.cost_usd if t else 0.0,
                                "landed_at": c["landed_at"], "commits": [c]})
            else:
                entries.append({"type": "workgang", **c})
        for e in entries:
            if e["type"] == "merge":
                e["added"] = sum(c["added"] for c in e["commits"])
                e["deleted"] = sum(c["deleted"] for c in e["commits"])
                areas: dict[str, int] = {}
                for c in e["commits"]:
                    for a, n in c["areas"].items():
                        areas[a] = areas.get(a, 0) + n
                e["areas"] = areas
                e["files"] = len({f["path"] for c in e["commits"] for f in c["files"]})
        return entries

    def task_detail(self, task_id: str) -> dict[str, Any]:
        t = self.store.task(task_id)
        if t is None:
            raise KeyError(task_id)
        reason = self.schedule_reason(task_id)
        return {"task": {**t.to_dict(), "schedule_reason": reason}, "schedule_reason": reason,
                "events": self.store.events(task_id),
                "inbox": [i.to_dict() for i in self.store.inbox(open_only=False, task_id=task_id)],
                "comments": self.store.comments(task_id),
                "worktree": str(self.git.worktree_path(task_id)) if self.git.worktree_exists(task_id) else None,
                "drafts": self._drafts_of(task_id),
                "lint": self.lint_drafts(task_id) if self._drafts_of(task_id) else None,
                "critique": self.critique_of(task_id) if self._drafts_of(task_id) else None,
                "runs": self.store.runs(limit=100, task_id=task_id),
                "commits": self.store.commits(limit=200, task_id=task_id),
                "grants": [g.pattern for g in self.store.grants_for(t) if not g.once and g.scope == "task"],
                "grant_records": self.list_grants(task_id=task_id),
                "notes": self.store.notes(task_id=task_id),
                "contracts": contracts.report(self, t),
                "queued_mail": self.store.get_setting(f"mail:{task_id}", [])}

    def read_review(self, task_id: str, path: str) -> str:
        wt = self.git.worktree_path(task_id)
        for base in (wt, self.repo):
            root = base.resolve()
            p = (root / path).resolve()
            if p.is_file() and p.is_relative_to(root):
                return p.read_text(encoding="utf-8", errors="replace")
        raise FileNotFoundError(path)


@dataclass
class DraftDecisions:
    """Per-draft decisions in a plan review response (T23): rejected draft ids with their reasons, and validated
    edits of spec fields. Drafts in neither are accepted as proposed."""
    rejected: dict[str, str] = field(default_factory=dict)
    edits: dict[str, dict[str, Any]] = field(default_factory=dict)


def _item_words(item: Any) -> set[str]:
    """Content words of an inbox item (its questions, summary, command or reason), for duplicate suggestions."""
    p = item.payload or {}
    parts = [str(q.get("question", "")) for q in p.get("questions") or [] if isinstance(q, dict)]
    parts += [str(p.get(k) or "") for k in ("summary", "describe", "reason", "body", "path")]
    return {w for w in re.findall(r"[a-z0-9_./-]{3,}", " ".join(parts).lower()) if w not in _STOPWORDS}


# What agents say when asked to resume a session they have no transcript for (Claude Code: "No conversation found with
# session ID: ..."). Matched case-insensitively against the failure of a resumed run only.
STALE_SESSION_WORDS = ("no conversation found", "session not found", "unknown session", "no such session",
                       "invalid session id")


def _stale_session(message: str) -> bool:
    low = message.lower()
    return any(w in low for w in STALE_SESSION_WORDS)


def _session_lost(failure: dict[str, Any]) -> bool:
    """A resumed run's failure says the agent doesn't know the session: the structured ``session_not_found`` code
    (T10), or, from a backend that doesn't classify, the words agents use for it."""
    return failure.get("code") == "session_not_found" or _stale_session(str(failure.get("message") or ""))


def _run_label(bridge: Bridge, result: Any) -> str:
    if result.budget_exceeded and not bridge.signalled:
        return "budget"
    if bridge.permission:
        return "permission"
    if bridge.questions:
        return "question"
    if bridge.review:
        return "review"
    if bridge.blocked:
        return "blocked"
    if bridge.completed is not None:
        return "completed"
    if result.rate_limited_until is not None:
        return "rate_limited"
    if result.code in ("auth", "network"):
        return result.code
    return "error" if result.is_error else "no_signal"


# "Main moved" re-validates this many times in a row before asking the user (T2 decision 6)
MAX_MAIN_MOVES = merge.MAX_MAIN_MOVES   # re-exported; lives in merge.py

# Who a merge-gate failure is attributed to, by GateResult.stage
_GATE_ACTORS = {"rebase": "git", "scope": "git", "merge": "git", "push": "git", "gate": "ci", "ci": "ci",
                "review": "agent", "pr_review": "user", "acceptance": "ci", "integration": "ci",
                "control_files": "user"}


def _scope_files(output: str) -> list[str]:
    return [ln[2:].strip() for ln in output.splitlines() if ln.startswith("- ")]


def dumps(o: Any) -> str:
    return json.dumps(o, default=str)


def _with_critique(lint: dict[str, Any], critique: dict[str, Any]) -> dict[str, Any]:
    """The lint report shown on a plan review, plus the critic's objections as advisory ``critique`` findings (one
    per line), so every client that lists lint findings shows them too. Never errors: they don't block approval,
    and the approval gate lints the drafts afresh."""
    if critique.get("state") == "done":
        lines = [ln.strip(" -*\t") for ln in str(critique.get("objections") or "").splitlines()]
        msgs = [ln for ln in lines if ln]
    else:
        msgs = [f"Plan critique {critique.get('state')}: {critique.get('reason') or 'no reason given'}"]
    found = [{"rule": "critique", "severity": "warning", "message": m[:2000], "task": "", "related": [],
              "hint": "From the plan critic (advisory)", "source": "critique"} for m in msgs[:50]]
    return {**lint, "warnings": int(lint.get("warnings", 0)) + len(found),
            "findings": [*lint.get("findings", []), *found]}


def _proposed_acceptance(p: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        return specs.normalise_acceptance(p.get("acceptance"))
    except ValueError as e:
        raise ValueError(f"task '{p.get('key')}': {e}") from None


def _check_model_fields(fields: dict[str, Any], config: Config) -> None:
    effort = str(fields.get("effort") or "").strip()
    if effort and effort not in EFFORTS:
        raise ValueError(f"effort must be one of {', '.join(EFFORTS)}")
    agent = str(fields.get("agent") or "").strip()
    if agent and not isinstance((config.get("agents") or {}).get(agent), dict):
        raise ValueError(f"unknown agent '{agent}' (define it under [agents.{agent}] in config.toml)")
