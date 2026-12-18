"""Domain model: task kinds, statuses and the transition rules between them."""
from __future__ import annotations

import hashlib
import json
import re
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
    # MERGING -> CANCELLED: a cancel honoured at a merge step boundary before the compare-and-swap (T2/5)
    Status.MERGING: {Status.DONE, Status.READY, Status.ERROR, Status.PR_OPEN, Status.CANCELLED},
    Status.PR_OPEN: {Status.DONE, Status.READY, Status.ERROR, Status.REJECTED, Status.CANCELLED},
    Status.ERROR: {Status.READY, Status.REJECTED, Status.CANCELLED, Status.DONE, Status.RUNNING,
                   Status.MERGING, Status.PR_OPEN},
    Status.DONE: {Status.READY},          # rollback reopens
    Status.REJECTED: {Status.READY, Status.DRAFT},
    Status.CANCELLED: {Status.READY},
}


# ==== acceptance checks (decision T13) =========================================================
# A task's ``acceptance:`` front matter is a list of checks. ``command`` checks run a shell command (the merge gate's
# run on the candidate SHA is the evidence); ``human`` checks are confirmed by a person; ``review`` checks are
# advisory: recorded, never satisfying ``required``.
ACCEPTANCE_KINDS = ("command", "human", "review")
ACCEPTANCE_KEYS = ("id", "description", "kind", "command", "required")
CHECK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


# JSON Schema of the ``acceptance`` list, for tool definitions (planner's propose_tasks, MCP create/edit_task).
ACCEPTANCE_SCHEMA: dict[str, Any] = {
    "type": "array",
    "description": "Acceptance checks. Build tasks should have at least one command check. kind 'command' runs "
                   "`command` in the worktree (exit 0 = pass); 'human' is confirmed by a person; 'review' is "
                   "advisory and never required. required defaults to true (false for review).",
    "items": {"type": "object", "properties": {
        "id": {"type": "string", "description": "Short id, unique in the task, e.g. 'tests'"},
        "description": {"type": "string", "description": "What the check shows; needed for human and review"},
        "kind": {"type": "string", "enum": list(ACCEPTANCE_KINDS)},
        "command": {"type": "string", "description": "command checks only: shell command, e.g. 'python -m pytest -q'"},
        "required": {"type": "boolean"},
    }, "required": ["id", "kind"], "additionalProperties": False},
}


def _check_error(i: int, cid: Any, msg: str) -> ValueError:
    where = f"acceptance[{i}]" + (f" (id {cid!r})" if isinstance(cid, str) and cid else "")
    return ValueError(f"{where}: {msg}")


def normalise_check(raw: Any, i: int = 0) -> dict[str, Any]:
    """One acceptance check in its canonical form (all five keys). Raises ValueError with a clear message."""
    if not isinstance(raw, dict):
        raise _check_error(i, None, f"a check is a mapping with id, kind, ... ; got {raw!r}")
    cid = raw.get("id")
    unknown = sorted(str(k) for k in raw if k not in ACCEPTANCE_KEYS)
    if unknown:
        raise _check_error(i, cid, f"unknown key(s) {', '.join(unknown)}; a check has {', '.join(ACCEPTANCE_KEYS)}")
    if not isinstance(cid, str) or not CHECK_ID.fullmatch(cid.strip()):
        raise _check_error(i, cid, f"id must be 1-64 letters, digits, '.', '_' or '-' (starting with a letter or "
                                   f"digit), not {cid!r}")
    cid = cid.strip()
    kind = raw.get("kind", "command" if raw.get("command") else None)
    if kind not in ACCEPTANCE_KINDS:
        raise _check_error(i, cid, f"kind must be one of {', '.join(ACCEPTANCE_KINDS)}, not {kind!r}")
    description = raw.get("description")
    if description is None:
        description = ""
    if not isinstance(description, str):
        raise _check_error(i, cid, f"description must be text, not {description!r}")
    description = description.strip()
    command = raw.get("command")
    if command is None:
        command = ""
    if not isinstance(command, str):
        raise _check_error(i, cid, f"command must be a single shell command line (text), not {command!r}")
    command = command.replace("\r\n", "\n").strip()
    if kind == "command" and not command:
        raise _check_error(i, cid, "a command check needs a non-empty command")
    if kind != "command" and command:
        raise _check_error(i, cid, f"only command checks have a command; a {kind} check describes what to check "
                                   "in description")
    if kind != "command" and not description:
        raise _check_error(i, cid, f"a {kind} check needs a description saying what to check")
    required = raw.get("required", kind != "review")
    if not isinstance(required, bool):
        raise _check_error(i, cid, f"required must be true or false, not {required!r}")
    if kind == "review" and required:
        raise _check_error(i, cid, "review checks are advisory and can't be required; use a human or command "
                                   "check, or set required: false")
    return {"id": cid, "description": description, "kind": kind, "command": command, "required": required}


def normalise_acceptance(value: Any) -> list[dict[str, Any]]:
    """A task's acceptance checks in canonical form; ``None``/empty means none. Raises ValueError."""
    if value is None or value == "" or value == []:
        return []
    if not isinstance(value, list):
        raise ValueError(f"acceptance must be a list of checks, not {type(value).__name__}")
    checks = [normalise_check(c, i) for i, c in enumerate(value)]
    seen: set[str] = set()
    for i, c in enumerate(checks):
        if c["id"] in seen:
            raise _check_error(i, c["id"], "duplicate id; every check of a task needs its own id")
        seen.add(c["id"])
    return checks


def check_version(check: dict[str, Any]) -> str:
    """The version of a check: sha256 (hex) of its normalised definition, description excluded (T13). A waiver is
    bound to (task, check id, version), so rewording a description keeps it while changing the command does not."""
    c = normalise_check(check)
    canon = {k: c[k] for k in ACCEPTANCE_KEYS if k != "description"}
    return hashlib.sha256(json.dumps(canon, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def acceptance_warnings(kind: Kind | str, acceptance: list[dict[str, Any]]) -> list[str]:
    """Advice about a task's checks. A build task without a command check is warned about, not refused (T14)."""
    if str(kind) == "build" and not any(c.get("kind") == "command" for c in acceptance or []):
        return [("build task has no command acceptance check; add one under acceptance: (e.g. "
                 "{id: tests, kind: command, command: 'python -m pytest -q'}) so the merge gate can verify it")]
    return []


# ==== sizing and uncertainty (T24) ==============================================================
# Optional planning metadata on a task, kept together in ``Task.sizing`` (only the keys that are set). In task front
# matter, ``propose_tasks`` and the API's flat form the keys sit at the top level: ``size`` (t-shirt size),
# ``uncertainty`` and ``risk`` (low/medium/high) and ``expected_files`` (paths or globs the task should change).
SIZES = ("xs", "s", "m", "l", "xl")
LEVELS = ("low", "medium", "high")
SIZING_KEYS = ("size", "uncertainty", "risk", "expected_files")
# JSON Schema fragments for tool definitions (planner's propose_tasks, MCP create/edit_task).
SIZING_SCHEMA: dict[str, Any] = {
    "size": {"type": "string", "enum": list(SIZES),
             "description": "T-shirt size: xs (minutes), s, m (a typical task), l, xl (should usually be split)"},
    "uncertainty": {"type": "string", "enum": list(LEVELS),
                    "description": "How unsure the approach is. High uncertainty calls for a spike (a grill or "
                                   "review task, or a task titled 'Spike ...') that this task depends on"},
    "risk": {"type": "string", "enum": list(LEVELS),
             "description": "Cost of getting it wrong. High risk calls for a human or review acceptance check"},
    "expected_files": {"type": "array", "items": {"type": "string"},
                       "description": "Paths or globs the task is expected to change (a forecast, not a limit)"},
}

SIZING_OBJECT_SCHEMA: dict[str, Any] = {"type": "object", "properties": SIZING_SCHEMA, "additionalProperties": False,
                                        "description": "Optional sizing metadata (T24); omitted keys are unset"}


def _level(key: str, value: Any, allowed: tuple[str, ...]) -> str:
    text = str(value or "").strip().lower()
    if text and text not in allowed:
        raise ValueError(f"{key} must be one of {', '.join(allowed)}, not {value!r}")
    return text


def normalise_sizing(value: Any) -> dict[str, Any]:
    """Sizing metadata in canonical form: a dict with only the keys that are set. ``value`` may be ``None``, a
    ``sizing`` dict, or any mapping holding the keys flat (a task's front matter, a proposal); a nested ``sizing``
    dict in it is merged in. Raises ValueError naming the bad key."""
    if value is None or value == "":
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"sizing must be a mapping of {', '.join(SIZING_KEYS)}, not {type(value).__name__}")
    nested = value.get("sizing") or {}
    if not isinstance(nested, dict):
        raise ValueError(f"sizing must be a mapping of {', '.join(SIZING_KEYS)}, not {type(nested).__name__}")
    src = {**{k: value[k] for k in SIZING_KEYS if k in value}, **nested}
    unknown = sorted(set(nested) - set(SIZING_KEYS))
    if unknown:
        raise ValueError(f"unknown sizing key(s) {', '.join(unknown)} (known: {', '.join(SIZING_KEYS)})")
    out: dict[str, Any] = {}
    if size := _level("size", src.get("size"), SIZES):
        out["size"] = size
    for key in ("uncertainty", "risk"):
        if level := _level(key, src.get(key), LEVELS):
            out[key] = level
    files = src.get("expected_files")
    if files:
        from .scopes import normalise_patterns
        if not isinstance(files, (list, tuple, str)):
            raise ValueError(f"expected_files must be a list of paths, not {type(files).__name__}")
        if normalised := normalise_patterns([str(f) for f in files] if not isinstance(files, str) else files):
            out["expected_files"] = normalised
    return out


def sizing_front_matter(sizing: dict[str, Any]) -> dict[str, Any]:
    """The flat front-matter keys for a task's sizing, in canonical order."""
    return {k: (list(sizing[k]) if k == "expected_files" else sizing[k]) for k in SIZING_KEYS if sizing.get(k)}


# What actually happened, recorded when a task finishes (``Store`` fills it on the move to ``done``): session run
# time in seconds, the task's cost, and how many files its merge changed (None when unknown, e.g. a pull request).
ACTUAL_KEYS = ("duration_s", "cost_usd", "files_changed")


def normalise_actuals(value: Any) -> dict[str, Any]:
    """Recorded actuals in canonical form (known keys only, numbers); ``{}`` for none or anything unreadable."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {}
    for k in ACTUAL_KEYS:
        v = value.get(k)
        if isinstance(v, bool) or v is None:
            continue
        try:
            out[k] = int(v) if k == "files_changed" else round(float(v), 4 if k == "cost_usd" else 1)
        except (TypeError, ValueError):
            continue
    return out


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
    acceptance: list[dict[str, Any]] = field(default_factory=list)   # checks, canonical form (normalise_acceptance)
    # interface contracts (T25/T26), canonical form (contracts.normalise_produces / normalise_consumes):
    produces: list[dict[str, Any]] = field(default_factory=list)   # [{"path": str, "check": check dict | None}]
    consumes: list[str] = field(default_factory=list)              # repo paths another task produces
    sizing: dict[str, Any] = field(default_factory=dict)   # T24, canonical form (normalise_sizing); estimate stays apart
    actuals: dict[str, Any] = field(default_factory=dict)  # T24, recorded on done (normalise_actuals)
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
        d["acceptance"] = [dict(c) for c in self.acceptance]
        d["produces"] = [dict(c) for c in self.produces]
        d["consumes"] = list(self.consumes)
        d["sizing"] = {k: (list(v) if isinstance(v, list) else v) for k, v in self.sizing.items()}
        d["actuals"] = dict(self.actuals)
        d["acceptance_warnings"] = [] if self.status in TERMINAL else acceptance_warnings(self.kind, self.acceptance)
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
    CHECK = "check"        # a required human acceptance check the merge waits on (T16)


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
