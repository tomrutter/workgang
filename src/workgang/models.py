"""Domain model: task kinds, statuses and the transition rules between them."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Kind(StrEnum):
    PLAN = "plan"          # break a goal/plan into tasks (produces a review doc + proposed DAG)
    BUILD = "build"        # write code in a worktree, ends with the merge gate
    GRILL = "grill"        # Claude interviews the user
    REVIEW = "review"      # Claude writes a markdown doc for the user to approve
    EXTERNAL = "external"  # waits for outside data; resolved manually


class Status(StrEnum):
    DRAFT = "draft"                    # proposed by a planner, not yet approved
    BLOCKED = "blocked"                # dependencies not done
    READY = "ready"                    # runnable
    RUNNING = "running"
    NEEDS_INPUT = "needs_input"        # question / permission / review waiting on the user
    WAITING_EXTERNAL = "waiting_external"
    MERGING = "merging"
    PR_OPEN = "pr_open"                # landed as a pull request; waiting for it to merge (git.land = "pr")
    DONE = "done"
    REJECTED = "rejected"
    ERROR = "error"
    CANCELLED = "cancelled"


class Mode(StrEnum):
    ATTENDED = "attended"
    UNATTENDED = "unattended"
    PAUSED = "paused"


HUMAN_KINDS = {Kind.GRILL, Kind.REVIEW, Kind.EXTERNAL}
TERMINAL = {Status.DONE, Status.REJECTED, Status.CANCELLED}
ACTIVE = {Status.RUNNING, Status.MERGING}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# Who caused an event (the ``actor`` column of ``events``): the user, the scheduler, the agent in a session, the
# agent backend (SDK/CLI: crashes, caps, rate limits), git (rebase, scope, landing), CI or a local check, or
# Workgang itself (startup, reconcile, upgrade).
ACTORS = ("user", "scheduler", "agent", "backend", "git", "ci", "system")
REASON_MAX = 300   # an event's ``reason`` is one short sentence

# Allowed status transitions. Anything not listed is a bug and raises.
TRANSITIONS: dict[Status, set[Status]] = {
    Status.DRAFT: {Status.BLOCKED, Status.READY, Status.REJECTED, Status.CANCELLED},
    Status.BLOCKED: {Status.READY, Status.REJECTED, Status.CANCELLED, Status.DRAFT},
    Status.READY: {Status.RUNNING, Status.WAITING_EXTERNAL, Status.BLOCKED, Status.REJECTED,
                   Status.CANCELLED, Status.ERROR},
    Status.RUNNING: {Status.NEEDS_INPUT, Status.MERGING, Status.DONE, Status.ERROR, Status.READY,
                     Status.CANCELLED, Status.REJECTED},
    Status.NEEDS_INPUT: {Status.READY, Status.DONE, Status.REJECTED, Status.CANCELLED, Status.ERROR,
                         Status.MERGING, Status.RUNNING},
    Status.WAITING_EXTERNAL: {Status.DONE, Status.REJECTED, Status.CANCELLED, Status.READY},
    Status.MERGING: {Status.DONE, Status.READY, Status.ERROR, Status.PR_OPEN},
    Status.PR_OPEN: {Status.DONE, Status.READY, Status.ERROR, Status.REJECTED, Status.CANCELLED},
    Status.ERROR: {Status.READY, Status.REJECTED, Status.CANCELLED, Status.DONE, Status.RUNNING,
                   Status.MERGING, Status.PR_OPEN},
    Status.DONE: {Status.READY},          # rollback reopens
    Status.REJECTED: {Status.READY, Status.DRAFT},
    Status.CANCELLED: {Status.READY},
}


class TransitionError(ValueError):
    pass


def check_transition(old: Status, new: Status) -> None:
    if old == new:
        return
    if new not in TRANSITIONS[old]:
        raise TransitionError(f"illegal transition {old} -> {new}")


@dataclass
class Task:
    id: str
    plan_id: str
    title: str
    kind: Kind
    status: Status = Status.BLOCKED
    body: str = ""
    depends_on: list[str] = field(default_factory=list)
    priority: int = 0
    estimate: float = 1.0
    session_id: str | None = None
    outcome: str = ""
    fix_attempts: int = 0
    cost_usd: float = 0.0
    error: str = ""
    taken_over: bool = False
    pending_message: str = ""   # message to send when the session next resumes
    context_tokens: int = 0     # size of the session's context at its last turn
    handoffs: int = 0           # times the task moved to a fresh session via a handoff summary
    scope: list[str] = field(default_factory=list)   # write scope (globs); empty = plan default / anywhere
    model: str = ""             # model for this task's sessions; empty = per-kind default, then claude.model
    effort: str = ""            # reasoning effort (low/medium/high/xhigh/max); empty = default
    agent: str = ""             # agent profile from [agents.<name>]; empty = the default runner
    tier: int = 0               # model tiers escalated after failed fix attempts (runtime)
    pr_number: int = 0          # pull request, when the task landed as one (git.land = "pr")
    pr_url: str = ""
    deadline: str = ""          # optional ISO date or date-time; overdue tasks rank first within a priority
    created_at: float = 0.0
    updated_at: float = 0.0

    @property
    def needs_human(self) -> bool:
        return self.kind in HUMAN_KINDS or self.status == Status.NEEDS_INPUT

    def to_dict(self) -> dict[str, Any]:
        d = self.__dict__.copy()
        d["kind"] = str(self.kind)
        d["status"] = str(self.status)
        d["needs_human"] = self.needs_human
        return d


@dataclass
class Plan:
    id: str
    goal_id: str
    title: str
    body: str = ""
    priority: int = 0
    scope: list[str] = field(default_factory=list)   # default write scope for the plan's tasks

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


@dataclass
class Goal:
    id: str
    title: str
    body: str = ""

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


class InboxType(StrEnum):
    QUESTION = "question"
    REVIEW = "review"
    PERMISSION = "permission"
    EXTERNAL = "external"
    ERROR = "error"


@dataclass
class InboxItem:
    id: int
    task_id: str
    type: InboxType
    payload: dict[str, Any]
    open: bool = True
    response: dict[str, Any] | None = None
    created_at: float = 0.0
    resolved_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        d = self.__dict__.copy()
        d["type"] = str(self.type)
        return d
