"""The service layer (T52; design .workgang/reviews/T51.md): one set of operations that the HTTP API, the CLI and the
MCP server all call.

- ``Service`` wraps an ``Engine``. It has one ``async`` method per operation, takes plain arguments and returns
  JSON-ready dicts. Validation (required and unknown fields, types, enums) happens here, and every failure is a
  ``ServiceError(code, message, details)``: ``_translate`` turns the engine's ``KeyError``/``ValueError``/... into codes.
- ``OPERATIONS`` is the registry: each operation's name, HTTP method and ``/api/v1`` path, argument schema and flags.
  ``server.py`` generates the ``/api/v1`` routes from it (the legacy ``/api/...`` paths are aliases), ``mcp_server.py``
  takes its tool schemas from it and ``cli.py`` calls one operation per command.
- ``Client`` is how a caller reaches the operations: ``LocalClient`` over a ``Service`` in this process, ``HttpClient``
  over a running ``workgang serve``. ``connect(repo)`` picks the HTTP one when the project is being served.

Transport concerns stay out of here: tokens, the control key, the Host/Origin guard, which device answered, and what
only the desktop may do are the server's business.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Protocol

from . import __version__, evidence, ledger, metrics, timeline
from .config import redact
from .dag import CycleError
from .integration import INTEGRATION_ID, VERIFIED
from .models import ACCEPTANCE_SCHEMA, EFFORTS, InboxType, Kind, Mode, Status, TransitionError
from .models import SIZING_OBJECT_SCHEMA as SIZING_OBJ
from .profiles import effective as effective_security
from .redact import redact_export

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("workgang.service")

API_VERSION = 1
TASK_ACTIONS = ("retry", "restart", "reopen", "reject", "cancel", "resolve", "widen", "message")
EVENTS_LIMIT_DEFAULT, EVENTS_LIMIT_MAX = 200, 1000


# ==== errors ===================================================================================
class ServiceError(Exception):
    """The one error every operation raises. ``code`` is part of the v1 contract; ``message`` is not."""

    STATUS = {"bad_request": 400, "not_found": 404, "invalid_transition": 409, "conflict": 409, "no_open_item": 409,
              "ambiguous": 409, "refused": 422, "unauthorised": 401, "forbidden_origin": 403, "desktop_only": 403,
              "server_not_running": 503, "unsupported": 501, "internal": 500}
    EXIT = {"bad_request": 2, "not_found": 3, "invalid_transition": 4, "conflict": 4, "no_open_item": 4,
            "ambiguous": 4, "refused": 4, "unauthorised": 5, "forbidden_origin": 5, "desktop_only": 5,
            "server_not_running": 6, "unsupported": 6, "internal": 1}

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    @property
    def status(self) -> int:
        """The HTTP status; a code this version doesn't know counts as 500."""
        return self.STATUS.get(self.code, 500)

    @property
    def exit_code(self) -> int:
        return self.EXIT.get(self.code, 1)

    def to_dict(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}

    @classmethod
    def from_status(cls, status: int, message: str) -> ServiceError:
        """For a reply in the legacy string shape: the code from the HTTP status."""
        code = {400: "bad_request", 401: "unauthorised", 403: "forbidden_origin", 404: "not_found", 409: "conflict",
                422: "refused", 501: "unsupported", 503: "server_not_running"}.get(status, "internal")
        return cls(code, message)


def _key_message(e: KeyError) -> str:
    arg = e.args[0] if e.args else ""
    return str(arg) if isinstance(arg, str) and " " in arg else f"not found: {arg}"


@contextlib.contextmanager
def _translate() -> Iterator[None]:
    """The engine's exceptions as ServiceErrors (so the engine itself needs no change)."""
    try:
        yield
    except ServiceError:
        raise
    except TransitionError as e:
        raise ServiceError("invalid_transition", str(e)) from e
    except CycleError as e:
        raise ServiceError("conflict", str(e)) from e
    except KeyError as e:
        raise ServiceError("not_found", _key_message(e)) from e
    except FileNotFoundError as e:
        raise ServiceError("not_found", f"no such file: {e.args[-1] if e.args else e}") from e
    except PermissionError as e:
        raise ServiceError("refused", str(e)) from e
    except (ValueError, TypeError) as e:
        raise ServiceError("bad_request", str(e)) from e


def _not_found(kind: str, ident: Any) -> ServiceError:
    return ServiceError("not_found", f"no {kind} {ident}", {"kind": kind, "id": ident})


# ==== the registry =============================================================================
STR: dict[str, Any] = {"type": "string"}
STRS: dict[str, Any] = {"type": "array", "items": {"type": "string"}}
INT: dict[str, Any] = {"type": "integer"}
INTS: dict[str, Any] = {"type": "array", "items": {"type": "integer"}}
NUM: dict[str, Any] = {"type": "number"}
BOOL: dict[str, Any] = {"type": "boolean"}
OBJ: dict[str, Any] = {"type": "object"}
KINDS = [str(k) for k in Kind]
MODES = [str(m) for m in Mode]
_TYPES: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}
_TRUE = {"", "1", "true", "yes", "on"}


@dataclass(frozen=True)
class Op:
    """One operation: ``fn`` is the ``Service`` method, ``path`` is relative to ``/api/v1``. ``fixed`` arguments are
    implied by the operation (``tasks.cancel`` = ``tasks_action(action="cancel")``). ``desktop`` names an operation a
    paired phone may not do (T103 section 2); the server enforces it."""
    name: str
    method: str
    path: str
    fn: str
    props: dict[str, Any] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    summary: str = ""
    read_only: bool = False
    destructive: bool = False
    needs_server: bool = False
    status: int = 200
    desktop: str = ""
    fixed: dict[str, Any] = field(default_factory=dict)

    def schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": dict(self.props), "required": list(self.required),
                "additionalProperties": False}

    @property
    def path_params(self) -> list[str]:
        return [seg[1:-1] for seg in self.path.split("/") if seg.startswith("{") and seg.endswith("}")]

    def coerce(self, raw: dict[str, str]) -> dict[str, Any]:
        """Path and query-string values (always text) as the types the schema asks for. Unknown keys pass through
        unchanged for ``validate`` to refuse."""
        out: dict[str, Any] = {}
        for k, v in raw.items():
            typ = (self.props.get(k) or {}).get("type")
            try:
                if typ == "integer":
                    out[k] = int(v)
                elif typ == "number":
                    out[k] = float(v)
                elif typ == "boolean":
                    out[k] = str(v).strip().lower() in _TRUE
                elif typ == "array":
                    items = [x.strip() for x in str(v).split(",") if x.strip()]
                    out[k] = [int(x) for x in items] if (self.props[k].get("items") or {}).get("type") == "integer" \
                        else items
                else:
                    out[k] = v
            except ValueError:
                raise ServiceError("bad_request", f"{k} must be {'an' if typ == 'integer' else 'a'} {typ}",
                                   {"field": k}) from None
        return out

    def validate(self, args: dict[str, Any], strict: bool = True) -> dict[str, Any]:
        """The arguments checked against the schema: ``None`` means "not given"; unknown fields are refused
        (``strict``) or dropped (the legacy aliases, which always ignored them)."""
        args = {k: v for k, v in args.items() if v is not None}
        unknown = sorted(set(args) - set(self.props))
        if unknown and strict:
            raise ServiceError("bad_request", f"unknown field(s) for {self.name}: {', '.join(unknown)}",
                               {"field": unknown[0], "fields": unknown})
        args = {k: v for k, v in args.items() if k in self.props}
        missing = [k for k in self.required if k not in args]
        if missing:
            raise ServiceError("bad_request", f"missing field(s) for {self.name}: {', '.join(missing)}",
                               {"field": missing[0], "fields": missing})
        for k, v in args.items():
            spec = self.props[k]
            typ = spec.get("type")
            if typ == "number" and isinstance(v, str):      # a CLI or form value: "1.5"
                with contextlib.suppress(ValueError):
                    v = args[k] = float(v)
            if typ == "integer" and isinstance(v, str) and v.strip().lstrip("-").isdigit():
                v = args[k] = int(v)
            if typ and not _TYPES[typ](v):
                raise ServiceError("bad_request", f"{k} must be of type {typ}", {"field": k})
            if "enum" in spec and v not in spec["enum"]:
                raise ServiceError("bad_request", f"{k} must be one of {', '.join(map(str, spec['enum']))}",
                                   {"field": k, "allowed": spec["enum"]})
            items = spec.get("items") or {}
            if typ == "array" and items.get("type"):
                for x in v:
                    if not _TYPES[items["type"]](x) or ("enum" in items and x not in items["enum"]):
                        raise ServiceError("bad_request", f"{k} has an item of the wrong type or value: {x!r}",
                                           {"field": k})
        return args


TASK_FIELDS: dict[str, Any] = {
    "title": STR, "body": STR, "kind": {"type": "string", "enum": KINDS}, "depends_on": STRS,
    "estimate": NUM, "priority": INT, "scope": STRS, "model": STR, "effort": {"type": "string", "enum": ["", *EFFORTS]},
    "agent": STR, "deadline": {"type": "string", "description": "YYYY-MM-DD, or empty for none"},
    "acceptance": ACCEPTANCE_SCHEMA, "sizing": SIZING_OBJ, "produces": STRS, "consumes": STRS,
}
TASK_ID = {"task_id": STR}
LIMIT = {"type": "integer", "description": "the most items to return"}


def _op(name: str, method: str, path: str, props: dict[str, Any] | None = None, required: tuple[str, ...] = (),
        summary: str = "", **kw: Any) -> Op:
    return Op(name, method, path, kw.pop("fn", name.replace(".", "_")), props or {}, required, summary, **kw)


OPERATIONS: list[Op] = [
    # ---- reads ----
    _op("project.ping", "GET", "/ping", summary="API version, Workgang version and the project's folder",
        read_only=True),
    _op("project.status", "GET", "/status", summary="The board: mode, running tasks, goals, plans, every task with "
        "its schedule reason and gates, caps and spend", read_only=True),
    _op("tasks.list", "GET", "/tasks", {"status": {"type": "array", "items": {"type": "string",
                                                                              "enum": [str(s) for s in Status]}},
                                        "plan": STR, "kind": {"type": "string", "enum": KINDS}},
        summary="Tasks, optionally filtered by status, plan or kind", read_only=True),
    _op("tasks.get", "GET", "/tasks/{task_id}", {**TASK_ID, "events": {**INT, "description": "how many recent "
                                                                       "events (default 50)"}}, ("task_id",),
        summary="One task in full: spec, status, inbox items, runs, commits, notes, merge operations, evidence and "
        "its latest events", read_only=True),
    _op("tasks.events", "GET", "/tasks/{task_id}/events", {**TASK_ID, "after": INT, "limit": LIMIT}, ("task_id",),
        summary="A task's events after an event id", read_only=True),
    _op("tasks.timeline", "GET", "/tasks/{task_id}/timeline", {**TASK_ID, "after": INT, "all": BOOL}, ("task_id",),
        summary="A task's timeline from the event log (all: with the session transcript)", read_only=True),
    _op("tasks.diff", "GET", "/tasks/{task_id}/diff", TASK_ID, ("task_id",), summary="The task branch's diff",
        read_only=True),
    _op("tasks.review_doc", "GET", "/tasks/{task_id}/review", {**TASK_ID, "path": STR}, ("task_id", "path"),
        summary="A review document from the task's worktree or main", read_only=True),
    _op("events.recent", "GET", "/events", {"limit": LIMIT}, summary="The newest events of the whole project",
        read_only=True),
    _op("inbox.list", "GET", "/inbox", {"all": BOOL}, summary="Inbox items (all: answered ones too), with triage "
        "and links", read_only=True),
    _op("inbox.get", "GET", "/inbox/{item_id}", {"item_id": INT}, ("item_id",), summary="One inbox item",
        read_only=True),
    _op("notes.list", "GET", "/notes", {"plan": STR, "task": STR, "limit": LIMIT},
        summary="Notes sessions shared with each other", read_only=True),
    _op("settings.get", "GET", "/settings", summary="Mode, parallel sessions and the config (secrets redacted)",
        read_only=True),
    _op("caps.get", "GET", "/caps", summary="Spending caps for both modes and the session budget", read_only=True),
    _op("ledger.costs", "GET", "/ledger/costs", summary="Spend by area, task and day", read_only=True),
    _op("ledger.commits", "GET", "/ledger/commits", {"limit": LIMIT}, summary="Commits on main, newest first",
        read_only=True),
    _op("metrics.get", "GET", "/metrics", {"goal": STR, "since": STR}, summary="Operational metrics from the event "
        "log", read_only=True),
    _op("rollback.points", "GET", "/rollback", summary="Rollback points (tags before each landing)", read_only=True),
    _op("doctor.run", "GET", "/doctor", summary="Readiness checks (git, agent, auth, gate, UI)", read_only=True),
    _op("agents.list", "GET", "/agents", summary="Configured agents and their capabilities", read_only=True),
    _op("integration.get", "GET", "/integration", summary="The integration stage: queue, open and failed "
        "candidates", read_only=True),
    _op("grants.list", "GET", "/grants", {"all": BOOL, "task": STR}, summary="Permission grants", read_only=True),
    _op("project.export", "GET", "/export", {"task": {**STR, "description": "one task only"},
                                              "transcripts": {**BOOL, "description": "include what sessions said "
                                                              "and ran (default: left out)"}},
        summary="Run status, events and evidence as one JSON document, secrets redacted and prompt bodies replaced "
        "by a size and hash", read_only=True),
    _op("api.schema", "GET", "/openapi.json", summary="This API's OpenAPI document", read_only=True),
    # ---- writes ----
    _op("goals.create", "POST", "/goals", {"title": STR, "body": STR, "auto_plan": BOOL}, ("title",),
        summary="Create a goal (with auto_plan, also a plan and a planning task)", status=201),
    _op("plans.create", "POST", "/plans", {"goal_id": STR, "title": STR, "body": STR, "with_planner": BOOL,
                                           "scope": STRS}, ("goal_id", "title"),
        summary="Create a plan under a goal", status=201),
    _op("plans.edit", "PATCH", "/plans/{plan_id}", {"plan_id": STR, "title": STR, "body": STR, "priority": INT,
                                                    "scope": STRS}, ("plan_id",), summary="Change a plan"),
    _op("plans.approve", "POST", "/plans/{plan_id}/approve", {"plan_id": STR, "text": STR}, ("plan_id",),
        summary="Approve the tasks the plan's planning task proposed"),
    _op("plans.reject", "POST", "/plans/{plan_id}/reject", {"plan_id": STR, "text": STR}, ("plan_id",),
        summary="Reject the tasks the plan's planning task proposed", destructive=True),
    _op("tasks.create", "POST", "/tasks", {"plan_id": STR, **TASK_FIELDS}, ("plan_id", "title"),
        summary="Add a task to a plan", status=201),
    _op("tasks.edit", "PATCH", "/tasks/{task_id}", {**TASK_ID, **TASK_FIELDS}, ("task_id",),
        summary="Change a task's spec fields"),
    _op("tasks.action", "POST", "/tasks/{task_id}/action",
        {**TASK_ID, "action": {"type": "string", "enum": list(TASK_ACTIONS)}, "text": STR}, ("task_id", "action"),
        summary="Act on a task (the action in the body)", destructive=True),
    *[_op(f"tasks.{a}", "POST", f"/tasks/{{task_id}}/{a}", {**TASK_ID, "text": STR},
          ("task_id", "text") if a == "message" else ("task_id",), fn="tasks_action", fixed={"action": a},
          destructive=a in ("reject", "cancel", "restart"),
          summary={"retry": "Retry the task (text: a hint)", "restart": "Restart with a fresh session",
                   "reopen": "Reopen a finished task", "reject": "Reject the task", "cancel": "Cancel the task",
                   "resolve": "Resolve an external task (text: the outcome)",
                   "widen": "Add the globs in text to the write scope",
                   "message": "Send text to the task's session"}[a])
      for a in TASK_ACTIONS],
    _op("tasks.review", "POST", "/tasks/{task_id}/review",
        {**TASK_ID, "verdict": {"type": "string", "enum": ["approve", "changes", "reject"]}, "text": STR},
        ("task_id", "verdict"), fn="reviews_decide", summary="Decide the task's open review"),
    _op("tasks.comment", "POST", "/tasks/{task_id}/comments", {**TASK_ID, "body": STR, "quote": STR},
        ("task_id", "body"), summary="Comment on a task", status=201),
    _op("checks.waive", "POST", "/tasks/{task_id}/checks/{check_id}/waive",
        {**TASK_ID, "check_id": STR, "reason": STR, "by": STR}, ("task_id", "check_id", "reason"),
        summary="Waive an acceptance check (a person only; the reason is logged)"),
    _op("tasks.broadcast", "POST", "/broadcast", {"text": STR, "task_ids": STRS}, ("text",),
        summary="Send text to every running session (or those listed)"),
    _op("takeover.end", "POST", "/tasks/{task_id}/takeover_end",
        {**TASK_ID, "action": {"type": "string", "enum": ["resume", "done", "reject", "retry"]}, "text": STR},
        ("task_id",), summary="End a terminal take-over", desktop="Terminal take-over"),
    _op("inbox.respond", "POST", "/inbox/{item_id}/respond",
        {"item_id": INT, "response": OBJ, "apply_to": INTS, "standing": STR}, ("item_id", "response"),
        summary="Answer an inbox item"),
    _op("inbox.link", "POST", "/inbox/link", {"items": INTS}, ("items",), summary="Link inbox items"),
    _op("inbox.unlink", "POST", "/inbox/{item_id}/unlink", {"item_id": INT}, ("item_id",),
        summary="Take an item out of its link group"),
    _op("project.set_mode", "PUT", "/mode", {"mode": {"type": "string", "enum": MODES}}, ("mode",),
        summary="Set the scheduling mode"),
    _op("project.pause", "POST", "/pause", summary="Pause: no new sessions start"),
    _op("project.resume", "POST", "/resume", {"mode": {"type": "string", "enum": ["attended", "unattended"]}},
        summary="Resume (attended unless mode says otherwise) and clear a rate-limit pause"),
    _op("project.clear_pause", "POST", "/clear_pause", summary="Clear a rate-limit pause"),
    _op("project.set_parallel", "PUT", "/parallel", {"max_parallel": INT}, ("max_parallel",),
        summary="Set how many sessions run at once", desktop="Changing parallel sessions"),
    _op("caps.update", "PUT", "/caps", {"mode": {"type": "string", "enum": ["attended", "unattended"]},
                                        "max_tasks": INT, "max_usd": NUM, "session_budget_usd": NUM},
        summary="Change a mode's caps and/or the session budget", desktop="Changing spending caps"),
    _op("caps.reset", "POST", "/caps/reset", {"mode": {"type": "string", "enum": ["attended", "unattended"]}},
        ("mode",), summary="Reset a mode's cap counters", desktop="Resetting spending caps"),
    _op("rollback.run", "POST", "/rollback", {"task_id": STR}, ("task_id",), summary="Move main back to just "
        "before the task landed and reopen it and everything after it", destructive=True,
        desktop="Rolling back main"),
    _op("prs.poll", "POST", "/prs/poll", summary="Check open pull requests now"),
    _op("grants.revoke", "POST", "/grants/{grant_id}/revoke", {"grant_id": INT, "by": STR, "reason": STR},
        ("grant_id",), summary="Revoke a permission grant"),
]
BY_NAME: dict[str, Op] = {o.name: o for o in OPERATIONS}


def op(name: str) -> Op:
    try:
        return BY_NAME[name]
    except KeyError:
        raise ServiceError("bad_request", f"unknown operation {name}") from None


# ==== the OpenAPI document (T53; policy in docs/api.md) ======================================
# Generated from the registry, so it can't drift from the routes. tests/test_server.py compares the served document
# with the committed docs/openapi.json and the generated tables in docs/api.md and the orchestrate skill's
# http-api.md; WORKGANG_UPDATE_API_DOCS=1 rewrites them after a deliberate change.
ERROR_CODES: dict[str, str] = {
    "bad_request": "Malformed JSON, a wrong type, a missing or unknown field (`details.field`)",
    "not_found": "Unknown task, plan, goal, inbox item, grant or rollback point (`details.kind`, `details.id`)",
    "invalid_transition": "The task's status doesn't allow it (`models.TRANSITIONS`)",
    "conflict": "Already answered, the task is running, a dependency cycle, a merge in progress",
    "no_open_item": "A review or plan decision found nothing waiting",
    "ambiguous": "More than one candidate (`details.candidates`)",
    "refused": "A policy refused it: write scope, caps, a check only a person may decide",
    "unauthorised": "The token or this run's control key is missing or wrong",
    "forbidden_origin": "The Host, Origin or Content-Type check failed",
    "desktop_only": "Only the computer running Workgang may do this, not a paired phone",
    "server_not_running": "The operation needs a running `workgang serve`",
    "unsupported": "The task's agent backend lacks the capability",
    "internal": "Anything unexpected (logged by the server)",
}
# The legacy /api/... paths that are aliases of a v1 operation for the rest of 0.x (decision T51 1a). They ignore
# unknown fields, answer errors as {"error": "<message>"} and send ``Deprecation: true``.
LEGACY_ALIASES: dict[str, list[str]] = {
    "project.status": ["GET /api/state"],
    "events.recent": ["GET /api/activity"],
    "goals.create": ["POST /api/goals"],
    "plans.create": ["POST /api/plans"],
    "plans.edit": ["PATCH /api/plans/{id}"],
    "tasks.create": ["POST /api/tasks"],
    "tasks.get": ["GET /api/tasks/{id}"],
    "tasks.edit": ["PATCH /api/tasks/{id}"],
    "tasks.events": ["GET /api/tasks/{id}/events"],
    "tasks.timeline": ["GET /api/tasks/{id}/timeline"],
    "tasks.diff": ["GET /api/tasks/{id}/diff"],
    "tasks.review_doc": ["GET /api/tasks/{id}/review"],
    "tasks.action": ["POST /api/tasks/{id}/action"],
    "tasks.message": ["POST /api/tasks/{id}/message"],
    "tasks.comment": ["POST /api/tasks/{id}/comments"],
    "checks.waive": ["POST /api/tasks/{id}/checks/{check}/waive"],
    "tasks.broadcast": ["POST /api/broadcast"],
    "takeover.end": ["POST /api/tasks/{id}/takeover_end"],
    "integration.get": ["GET /api/integration"],
    "notes.list": ["GET /api/notes"],
    "doctor.run": ["GET /api/doctor"],
    "agents.list": ["GET /api/agents"],
    "prs.poll": ["POST /api/prs/poll"],
    "inbox.list": ["GET /api/inbox"],
    "inbox.get": ["GET /api/inbox/{id:int}"],
    "inbox.respond": ["POST /api/inbox/{id:int}/respond"],
    "inbox.link": ["POST /api/inbox/link"],
    "inbox.unlink": ["POST /api/inbox/{id:int}/unlink"],
    "settings.get": ["GET /api/settings"],
    "project.set_mode": ["PUT /api/settings"],
    "project.set_parallel": ["PUT /api/settings"],
    "project.clear_pause": ["PUT /api/settings"],
    "grants.list": ["GET /api/grants"],
    "grants.revoke": ["POST /api/grants/{id:int}/revoke"],
    "rollback.points": ["GET /api/rollback"],
    "rollback.run": ["POST /api/rollback"],
    "ledger.costs": ["GET /api/ledger/costs"],
    "ledger.commits": ["GET /api/ledger/commits"],
    "metrics.get": ["GET /api/metrics"],
    "caps.get": ["GET /api/caps"],
    "caps.update": ["PUT /api/caps"],
    "caps.reset": ["POST /api/caps/reset"],
}
_REF = "#/components/schemas/"


def _ref(name: str) -> dict[str, Any]:
    return {"$ref": _REF + name}


def _items(of: dict[str, Any], paged: bool = False) -> dict[str, Any]:
    props: dict[str, Any] = {"items": {"type": "array", "items": of}}
    if paged:
        props["next_after"] = {"type": ["integer", "null"], "description": "pass as ?after= for the next page; "
                                                                           "null when there is nothing more"}
    return {"type": "object", "properties": props, "required": ["items"]}


_OK = {"type": "object", "properties": {"ok": BOOL}}
_MODE_VIEW = {"type": "object", "properties": {"mode": {"type": "string", "enum": MODES}, "max_parallel": INT,
                                               "paused_until": NUM}}
RESULTS: dict[str, dict[str, Any]] = {
    "project.ping": {"type": "object", "properties": {"api_version": INT, "version": STR, "repo": STR},
                     "required": ["api_version", "version"]},
    "project.status": {"type": "object", "properties": {"api_version": INT, "mode": STR, "max_parallel": INT,
                                                        "tasks": {"type": "array", "items": _ref("Task")},
                                                        "goals": {"type": "array", "items": OBJ},
                                                        "plans": {"type": "array", "items": OBJ}},
                       "required": ["api_version", "tasks"]},
    "tasks.list": _items(_ref("Task")),
    "tasks.get": {"type": "object", "properties": {"task": _ref("Task"),
                                                   "inbox": {"type": "array", "items": _ref("InboxItem")},
                                                   "events": _items(_ref("Event"), paged=True),
                                                   "runs": {"type": "array", "items": OBJ},
                                                   "merge_ops": {"type": "array", "items": OBJ},
                                                   "evidence": {"type": "array", "items": OBJ}},
                  "required": ["task"]},
    "tasks.events": _items(_ref("Event"), paged=True),
    "events.recent": _items(_ref("Event")),
    "inbox.list": _items(_ref("InboxItem")),
    "inbox.get": _ref("InboxItem"),
    "inbox.respond": {"type": "object", "properties": {"ok": BOOL, "applied": INTS, "skipped": INTS,
                                                       "standing": BOOL}, "required": ["ok"]},
    "tasks.review": {"type": "object", "properties": {"ok": BOOL, "item_id": INT, "task_id": STR}},
    "plans.approve": {"type": "object", "properties": {"ok": BOOL, "item_id": INT, "task_id": STR}},
    "plans.reject": {"type": "object", "properties": {"ok": BOOL, "item_id": INT, "task_id": STR}},
    "tasks.create": _ref("Task"), "tasks.edit": _ref("Task"), "tasks.action": _ref("Task"),
    "takeover.end": _ref("Task"),
    **{f"tasks.{a}": _ref("Task") for a in TASK_ACTIONS if a != "message"},
    "tasks.message": {"type": "object", "properties": {"delivery": {"type": "string", "enum": ["live", "queued"]}}},
    "tasks.diff": {"type": "object", "properties": {"task_id": STR, "diff": STR}},
    "tasks.review_doc": {"type": "object", "properties": {"task_id": STR, "path": STR, "text": STR}},
    "goals.create": {"type": "object", "properties": {"id": STR, "title": STR, "body": STR}, "required": ["id"]},
    "plans.create": _ref("Plan"), "plans.edit": _ref("Plan"),
    "notes.list": _items(OBJ), "ledger.commits": _items(OBJ), "rollback.points": _items(OBJ),
    "doctor.run": _items(OBJ), "grants.list": _items(OBJ),
    "inbox.link": {**_OK, "properties": {**_OK["properties"], "items": INTS}},
    "inbox.unlink": {**_OK, "properties": {**_OK["properties"], "items": INTS}},
    "project.set_mode": _MODE_VIEW, "project.pause": _MODE_VIEW, "project.resume": _MODE_VIEW,
    "project.clear_pause": _MODE_VIEW, "project.set_parallel": _MODE_VIEW,
    "rollback.run": {"type": "object", "properties": {"reopened": STRS}},
    "project.export": {"type": "object", "required": ["format", "api_version", "status", "tasks"], "properties": {
        "format": {"type": "string", "const": "workgang-export"}, "api_version": INT, "workgang_version": STR,
        "exported_at": STR, "task": {"type": ["string", "null"]}, "redacted": BOOL, "prompts": STR,
        "transcripts": STR, "status": OBJ, "inbox": {"type": "array", "items": _ref("InboxItem")},
        "project_events": {"type": "array", "items": OBJ},
        "tasks": {"type": "array", "items": {"type": "object", "properties": {
            "task": _ref("Task"), "events": {"type": "array", "items": OBJ}, "runs": {"type": "array", "items": OBJ},
            "merge_ops": {"type": "array", "items": OBJ}, "evidence": {"type": "array", "items": OBJ}}}}}},
    "prs.poll": _OK, "grants.revoke": _OK, "checks.waive": _OK,
    "api.schema": {"type": "object", "description": "An OpenAPI 3.1 document"},
}
COMPONENT_SCHEMAS: dict[str, dict[str, Any]] = {
    "Error": {"type": "object", "required": ["error"], "properties": {"error": {
        "type": "object", "required": ["code", "message", "details"], "properties": {
            "code": {"type": "string", "description": "Part of the contract. Codes: " + ", ".join(ERROR_CODES)
                     + ". New codes may be added: treat one you don't know by its HTTP status class."},
            "message": {"type": "string", "description": "For people; may change in any release"},
            "details": {"type": "object"}}}}},
    "Task": {"type": "object", "required": ["id", "plan_id", "title", "kind", "status"], "properties": {
        "id": STR, "plan_id": STR, "title": STR, "kind": {"type": "string", "enum": KINDS},
        "status": {"type": "string", "enum": [str(s) for s in Status]}, "body": STR, "depends_on": STRS,
        "priority": INT, "estimate": NUM, "deadline": STR, "scope": STRS, "model": STR, "effort": STR,
        "agent": STR, "cost_usd": NUM, "error": STR, "pr_url": STR, "acceptance": {"type": "array", "items": OBJ},
        "schedule_reason": {"type": ["object", "null"]}}},
    "Plan": {"type": "object", "required": ["id", "goal_id", "title"], "properties": {
        "id": STR, "goal_id": STR, "title": STR, "body": STR, "priority": INT, "scope": STRS}},
    "InboxItem": {"type": "object", "required": ["id", "task_id", "type", "open", "payload"], "properties": {
        "id": INT, "task_id": STR, "type": {"type": "string", "enum": [str(t) for t in InboxType]}, "open": BOOL,
        "payload": OBJ, "response": {"type": ["object", "null"]}, "created_at": NUM,
        "resolved_at": {"type": ["number", "null"]}, "task": {"type": ["object", "null"]},
        "triage": {"type": ["object", "null"]}, "link_group": INT, "links": INTS}},
    "Event": {"type": "object", "required": ["id", "type", "data", "ts"], "properties": {
        "id": INT, "task_id": {"type": ["string", "null"]}, "type": STR, "data": OBJ, "ts": NUM, "v": INT,
        "actor": {"type": ["string", "null"]}}},
}
for _s in COMPONENT_SCHEMAS.values():
    if _s is not COMPONENT_SCHEMAS["Error"]:
        _s["additionalProperties"] = True     # responses only grow (docs/api.md): clients ignore unknown fields
_ERRORS = {400: "bad_request", 401: "unauthorised", 403: "forbidden_origin or desktop_only", 404: "not_found",
           409: "invalid_transition, conflict, no_open_item or ambiguous", 422: "refused", 500: "internal",
           501: "unsupported", 503: "server_not_running"}


def _error_statuses(o: Op) -> list[int]:
    out = [400, 401, 403]
    if o.path_params or o.name in ("plans.create", "rollback.run", "inbox.link"):
        out.append(404)
    if not o.read_only:
        out += [409, 422]
    if o.name == "takeover.end":
        out += [501, 503]
    return sorted({*out, 500})


def openapi() -> dict[str, Any]:
    """The OpenAPI 3.1 document for ``/api/v1``, from ``OPERATIONS``."""
    paths: dict[str, dict[str, Any]] = {}
    for o in OPERATIONS:
        params: list[dict[str, Any]] = [
            {"name": p, "in": "path", "required": True, "schema": o.props.get(p, STR)} for p in o.path_params]
        body = {k: v for k, v in o.props.items() if k not in o.path_params}
        if o.method == "GET":
            for k, v in body.items():
                q: dict[str, Any] = {"name": k, "in": "query", "required": k in o.required, "schema": v}
                if v.get("type") == "array":
                    q.update(style="form", explode=False)     # comma-separated: ?status=ready,running
                params.append(q)
        entry: dict[str, Any] = {
            "operationId": o.name, "summary": o.summary or o.name, "tags": [o.name.split(".")[0]],
            "responses": {str(o.status): {"description": "OK", "content": {"application/json": {
                "schema": RESULTS.get(o.name, OBJ)}}},
                **{str(s): {"$ref": f"#/components/responses/E{s}"} for s in _error_statuses(o)}},
            "x-workgang": {"read_only": o.read_only, "destructive": o.destructive, "needs_control_key":
                           not o.read_only, **({"desktop_only": o.desktop} if o.desktop else {}),
                           **({"legacy_aliases": LEGACY_ALIASES[o.name]} if o.name in LEGACY_ALIASES else {})},
        }
        if params:
            entry["parameters"] = params
        if o.method != "GET" and body:
            req = [k for k in o.required if k in body]
            entry["requestBody"] = {"required": bool(req), "content": {"application/json": {"schema": {
                "type": "object", "properties": body, **({"required": req} if req else {}),
                "additionalProperties": False}}}}
        paths.setdefault("/api/v1" + o.path, {})[o.method.lower()] = entry
    return {
        "openapi": "3.1.0",
        "info": {"title": "Workgang local API", "version": str(API_VERSION),
                 "description": "The stable API of `workgang serve`. Compatibility policy: docs/api.md. "
                                "Changes (anything but GET) need this run's control key or the server token in "
                                "X-Workgang-Token, and Content-Type: application/json."},
        "servers": [{"url": "http://127.0.0.1:8765"}],
        "security": [{}, {"token": []}, {"bearer": []}],
        "paths": dict(sorted(paths.items())),
        "components": {
            "schemas": COMPONENT_SCHEMAS,
            "responses": {f"E{s}": {"description": f"Error: {codes}", "content": {"application/json": {
                "schema": _ref("Error")}}} for s, codes in _ERRORS.items()},
            "securitySchemes": {"token": {"type": "apiKey", "in": "header", "name": "X-Workgang-Token",
                                          "description": "The control key `workgang serve` printed, or the server "
                                                         "token"},
                                "bearer": {"type": "http", "scheme": "bearer"}},
        },
    }


def _md_args(o: Op) -> str:
    names = [k for k in o.props if k not in o.path_params]
    return ", ".join(f"`{k}`" + ("" if k in o.required else "?") for k in names) or ""


def api_reference_md() -> str:
    """The operations table that docs/api.md and the orchestrate skill's http-api.md carry between markers."""
    rows = ["| Endpoint | Operation | Arguments (`?` = optional) | What it does | Legacy alias (0.x) |",
            "|---|---|---|---|---|"]
    for o in OPERATIONS:
        flags = (" Destructive." if o.destructive else "") + (" Desktop only." if o.desktop else "")
        legacy = "<br>".join(f"`{a}`".replace("{id:int}", "{id}") for a in LEGACY_ALIASES.get(o.name, []))
        rows.append(f"| `{o.method} /api/v1{o.path}` | `{o.name}` | {_md_args(o)} | {o.summary}.{flags} | {legacy} |"
                    .replace("..", "."))
    return "\n".join(rows) + "\n"


API_MD_BEGIN = "<!-- BEGIN generated: operations (tests/test_server.py) -->"
API_MD_END = "<!-- END generated: operations -->"


def splice_reference(text: str) -> str:
    """``text`` with the generated operations table between the markers replaced by the current one."""
    head, rest = text.split(API_MD_BEGIN, 1)
    _old, tail = rest.split(API_MD_END, 1)
    return f"{head}{API_MD_BEGIN}\n{api_reference_md()}{API_MD_END}{tail}"


# ---- the four kinds of evidence (T20; design .workgang/reviews/T18.md section 4) ----------------------------------
# A task is done only after several independent things said yes. The UI shows each one apart rather than one "done":
#   task        the task gate (rebase, scope, gate.commands, acceptance command checks) on the task's own SHA
#   integration the integration gate (gate.integration_commands) on a candidate: main + one or more tasks (T19)
#   review      the independent reviewer agent (gate.reviewer) on the task's diff
#   human       a person's verdict on the task's human acceptance checks (T13/T16)
# Each gate's ``state``: off (does not apply), none (not run yet), queued/held/running, passed, failed, skipped
# (the integration stage was on but the task landed without a candidate: a docs-only change, say).
_OP_RUNNING = {"QUEUED", "PREPARING", "REBASING", "VALIDATING", "MAIN_MOVED"}
_OP_PASSED = {"AWAITING_CHECKS", "AWAITING_INTEGRATION", "ROLLBACK_POINT_CREATED", "LANDING", "LANDED", "PUSHING",
              "PR_OPENING", "AWAITING_PR", "SYNCING_MAIN", "COMPLETED"}
_OP_OPEN_INTEGRATION = {"QUEUED", "BUILDING", "VALIDATING", "MAIN_MOVED", "ROLLBACK_POINT_CREATED", "LANDING",
                        "LANDED"}
_CANDIDATE_FILES_MAX = 50


def _integration_log_dir(engine: Engine, op_id: str) -> Path:
    """``.workgang/evidence/integration/M<n>/`` (without creating it, unlike ``Integrator.log_dir``)."""
    return engine.fdir / evidence.EVIDENCE_DIR / "integration" / op_id


def _gate_failed_stage(engine: Engine, op: dict[str, Any]) -> str:
    for ev in reversed(engine.store.merge_op_events(op["id"])):
        if ev["type"] == "gate_failed":
            return str(ev["data"].get("stage") or "")
    return ""


def _latest_task_op(ops: list[dict[str, Any]]) -> dict[str, Any] | None:
    mine = [o for o in ops if o["kind"] not in ("rollback", "integration")]
    return mine[-1] if mine else None


def candidate_view(engine: Engine, op: dict[str, Any], *, full: bool = True) -> dict[str, Any]:
    """One integration candidate (an integration merge op): its tasks, SHAs, kept branch and logs, and the command
    that opens it in a scratch worktree. ``full`` adds what needs git or the file system."""
    rel = f".workgang/{evidence.EVIDENCE_DIR}/integration/{op['id']}"
    branch = op["candidate_branch"] or engine.git.integration_branch(op["id"])
    view: dict[str, Any] = {
        "id": op["id"], "state": op["state"], "error_class": op["error_class"] or "",
        "created_at": op["created_at"], "finished_at": op["finished_at"],
        "main": op["expected_old"] or op["base_sha"] or "", "candidate_sha": op["candidate_sha"] or "",
        "branch": branch, "log_dir": rel,
        "tasks": [{"task_id": r["task_id"], "position": r["position"], "status": r["status"],
                   "validated_sha": r["validated_sha"], "tip_sha": r["tip_sha"]}
                  for r in engine.store.op_tasks(op["id"])],
    }
    if not full:
        return view
    folder = _integration_log_dir(engine, op["id"])
    files = sorted(p.name for p in folder.iterdir() if p.is_file()) if folder.is_dir() else []
    failing: list[dict[str, Any]] = []
    if "candidate.json" in files:
        try:
            failing = json.loads((folder / "candidate.json").read_text(encoding="utf-8")).get("failing") or []
        except (OSError, ValueError):
            failing = []
    exists = bool(op["candidate_branch"]) and engine.git.ref_exists(f"refs/heads/{branch}")
    view.update({
        "branch_exists": exists, "files": files[:_CANDIDATE_FILES_MAX], "candidate_json": "candidate.json" in files,
        "failing": failing, "error": (op["error"] or "")[-4000:],
        "inspect": f"git worktree add --detach ../{op['id'].lower()}-inspect {branch}" if exists else "",
    })
    return view


def _task_gate(engine: Engine, op: dict[str, Any] | None, link: dict[str, Any] | None, full: bool) -> dict[str, Any]:
    if op is None:
        return {"state": "none"}
    st = op["state"]
    view: dict[str, Any] = {"state": "none", "op_id": op["id"], "sha": op["validated_sha"] or "", "stage": "",
                            "landed_sha": "", "evidence_applies": None}
    reached_queue = int(op.get("integration_seq") or 0) > 0
    if st in _OP_RUNNING:
        view["state"] = "running"
    elif st in _OP_PASSED:
        view["state"] = "passed" if op["validated_sha"] else "none"
    elif st == "ABORTED":
        view["state"] = "passed" if reached_queue else "none"
    else:   # FAILED_*: the task gate failed, unless the failure came from the integration stage after it passed
        stage = _gate_failed_stage(engine, op)
        if reached_queue or stage == "integration":
            view["state"] = "passed"
        else:
            view.update(state="failed", stage=stage or str(op["error_class"] or "").lower())
            if full:
                view["error"] = (op["error"] or "")[-4000:]
    if link is not None and link["status"] == "landed":   # landed inside a candidate, maybe as a cherry-pick
        view["landed_sha"] = link["tip_sha"]
        view["evidence_applies"] = bool(link["patch_id"]) and link["patch_id"] == link["task_patch_id"]
    elif op["landed_sha"] or op["pr_merge_sha"]:
        view["landed_sha"] = op["landed_sha"] or op["pr_merge_sha"]
        view["evidence_applies"] = True if op["landed_sha"] == op["validated_sha"] else None
    return view


def _integration_gate(engine: Engine, task_id: str, op: dict[str, Any] | None, links: list[dict[str, Any]],
                      full: bool) -> dict[str, Any]:
    store = engine.store
    enabled = engine.integrator.enabled()
    int_ops = {lk["op_id"]: store.merge_op(lk["op_id"]) for lk in links}
    failed = [o for o in dict.fromkeys(lk["op_id"] for lk in links)
              if (x := int_ops.get(o)) is not None and x["finished_at"] and x["state"] != "COMPLETED"
              and x["kind"] == "integration"]
    view: dict[str, Any] = {"state": "none" if enabled else "off", "enabled": enabled, "op_id": "",
                            "candidate_sha": "", "position": 0, "failed_candidates": failed}
    if op is None:
        return view
    link = next((lk for lk in reversed(links) if lk["task_op_id"] == op["id"]), None)
    iop = int_ops.get(link["op_id"]) if link else None
    inline = [r for r in store.evidence(task_id) if r.get("stage") == "integration" and r["op_id"] == op["id"]]
    st = op["state"]
    if st == "AWAITING_INTEGRATION":
        if iop is not None and not iop["finished_at"] and link is not None and link["status"] in ("included", "landed"):
            view.update(state="running", op_id=iop["id"], candidate_sha=iop["candidate_sha"] or "",
                        step=iop["state"])
        elif op["held"]:
            view.update(state="held")
        else:
            view.update(state="queued", position=engine.integrator.position(task_id),
                        paused=engine.integrator.paused())
    elif link is not None and link["status"] == "landed" and iop is not None:
        view.update(state="passed", op_id=iop["id"], candidate_sha=iop["candidate_sha"] or "",
                    batch_size=len(store.op_tasks(iop["id"])))
    elif inline:   # pull request mode: the checks ran on main + the task before the push (T18 decision 5)
        bad = [r for r in inline if r["status"] != evidence.PASSED]
        view.update(state="failed" if bad else "passed", op_id=op["id"], candidate_sha=inline[-1]["sha"])
    elif st.startswith("FAILED") and (link is not None and link["status"] == "failed"
                                      or _gate_failed_stage(engine, op) == "integration"):
        view.update(state="failed", op_id=link["op_id"] if link else op["id"],
                    candidate_sha=(iop or {}).get("candidate_sha") or "")
    elif st in _OP_PASSED and st != "AWAITING_CHECKS" and int(op.get("integration_seq") or 0) == 0 and enabled:
        view["state"] = "skipped"
    if full:
        chosen = view["op_id"]
        view["checks"] = [{"evidence_id": r["id"], "check_id": r["check_id"], "command": r["command"],
                           "status": r["status"], "sha": r["sha"], "exit_code": r["exit_code"],
                           "log_path": r["log_path"], "finished_at": r["finished_at"]}
                          for r in store.evidence(task_id) if r.get("stage") == "integration" and chosen
                          and r["op_id"] == chosen]
        view["failed_candidates"] = [candidate_view(engine, int_ops[o]) for o in failed if int_ops.get(o)]
    return view


def _review_gate(engine: Engine, t: Any, full: bool, events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if not engine.reviewer_applies(t):
        return {"state": "off"}
    view: dict[str, Any] = {"state": "none"}
    runs = [r for r in engine.store.runs(limit=50, task_id=t.id) if r.get("kind") == "reviewer"]
    if runs:   # newest first
        res = str(runs[0].get("result") or "")
        view["state"] = {"running": "running", "review_approve": "passed",
                         "review_changes": "failed"}.get(res, "failed" if res else "none")
        view["at"] = runs[0].get("ended_at") or runs[0].get("started_at")
        if res not in ("running", "review_approve", "review_changes"):
            view["note"] = f"the reviewer session ended without a verdict ({res})"
    if full:
        done = [e for e in (events if events is not None else engine.store.events(t.id))
                if e["type"] == "reviewer" and e["data"].get("state") == "done"]
        if done:
            view["comments"] = str(done[-1]["data"].get("comments") or "")[-4000:]
    return view


def _human_gate(report: dict[str, Any] | None) -> dict[str, Any]:
    human = [c for c in (report or {}).get("checks", []) if c["kind"] == "human"]
    if not human:
        return {"state": "off"}
    req = [c for c in human if c["required"]] or human
    if any(c["outcome"] == "failed" for c in req):
        state = "failed"
    elif all(c["outcome"] in (evidence.PASSED, evidence.WAIVED) for c in req):
        state = "passed"
    else:
        state = "pending"
    return {"state": state, "total": len(human), "ok": sum(c["outcome"] in (evidence.PASSED, evidence.WAIVED)
                                                           for c in human),
            "waived": sum(c["outcome"] == evidence.WAIVED for c in human),
            "awaiting_human": sum(c["state"] == "awaiting_human" for c in human),
            "checks": [{"id": c["id"], "state": c["state"], "required": c["required"]} for c in human]}


def task_gates(engine: Engine, t: Any, *, full: bool = False, report: dict[str, Any] | None = None,
               ops: list[dict[str, Any]] | None = None, events: list[dict[str, Any]] | None = None
               ) -> dict[str, Any]:
    """The four kinds of evidence for task ``t`` (see above). ``full`` (the task page) adds error text, the
    integration checks behind the verdict and each failed candidate with its branch and logs."""
    ops = engine.store.merge_ops(t.id) if ops is None else ops
    op = _latest_task_op(ops)
    links = engine.store.task_op_links(t.id)
    link = next((lk for lk in reversed(links) if op is not None and lk["task_op_id"] == op["id"]), None)
    if report is None and any(c.get("kind") == "human" for c in (t.acceptance or [])):
        report = evidence.task_report(engine, t)
    return {"task": _task_gate(engine, op, link, full),
            "integration": _integration_gate(engine, t.id, op, links, full),
            "review": _review_gate(engine, t, full, events),
            "human": _human_gate(report)}


def label_costs(engine: Engine, snap: dict[str, Any]) -> dict[str, Any]:
    """Source labels (T44) beside the cost figures of a board snapshot: each task's ``cost_usd`` gets
    ``cost_source``, ``cost_sources``, ``unavailable_runs`` and ``running_runs`` (:func:`ledger.cost_label`), and
    ``spend_today`` / ``spend_total`` get ``spend_today_label`` / ``spend_total_label`` in the same shape."""
    runs = engine.store.runs(limit=100_000)
    by_task: dict[str, list[dict[str, Any]]] = {}
    for r in runs:
        by_task.setdefault(r["task_id"], []).append(r)
    for d in snap.get("tasks", []):
        d.update(ledger.cost_label(by_task.get(d["id"], [])))
    if "spend_total" in snap:
        midnight = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
        snap["spend_total_label"] = ledger.cost_label(runs)
        snap["spend_today_label"] = ledger.cost_label([r for r in runs if r["started_at"] >= midnight])
    return snap


def task_cost_label(engine: Engine, task_id: str) -> dict[str, Any]:
    """:func:`ledger.cost_label` for all of one task's runs: the label of its ``cost_usd``."""
    return ledger.cost_label(engine.store.runs(limit=100_000, task_id=task_id))


def integration_overview(engine: Engine) -> dict[str, Any]:
    """The integration stage at a glance: settings, the queue, the open candidate and the failed candidates kept
    for inspection (newest first)."""
    integ = engine.integrator
    ops = [o for o in engine.store.merge_ops(INTEGRATION_ID) if o["kind"] == "integration"]
    open_op = next((o for o in ops if not o["finished_at"]), None)
    failed = sorted((o for o in ops if o["finished_at"] and o["state"] != "COMPLETED"),
                    key=lambda o: o["created_at"] or 0, reverse=True)
    cfg = engine.config
    days, keep = cfg.get("gate.integration_keep_days"), cfg.get("gate.integration_keep_failed")
    return {
        "enabled": integ.enabled(), "commands": integ.commands(), "batch_max": integ.batch_max(),
        "on_batch_failure": str(cfg.get("gate.integration_on_batch_failure") or "split"),
        "keep_days": 14 if days is None else days, "keep_failed": 10 if keep is None else keep,
        "paused": integ.paused(), "verified_sha": str(engine.store.get_setting(VERIFIED) or ""),
        "queue": [{"task_id": q["task_id"], "position": i, "validated_sha": q["validated_sha"] or "",
                   "single_only": bool(q["single_only"])} for i, q in enumerate(integ.queue(), 1)],
        "held": [q["task_id"] for q in engine.store.merge_ops(open_only=True)
                 if q["state"] == "AWAITING_INTEGRATION" and q["held"]],
        "open": candidate_view(engine, open_op, full=False) if open_op else None,
        "failed": [candidate_view(engine, o) for o in failed],
        "landed": len([o for o in ops if o["state"] == "COMPLETED"]),
    }


# ==== the service ==============================================================================
class Service:
    """The operations over one engine. ``local``: no background loop runs (the CLI, MCP without a server), so reads
    of the board refresh it first. ``token_set`` is shown by ``settings.get``."""

    def __init__(self, engine: Any, *, local: bool = False, token_set: bool = False) -> None:
        self.engine = engine
        self.local = local
        self.token_set = token_set

    async def call(self, name: str, args: dict[str, Any] | None = None, *, strict: bool = True,
                   **context: Any) -> Any:
        """Validate ``args`` against operation ``name`` and run it. ``context`` holds what no client may set through
        the schema (``actor`` for an agent relaying an answer)."""
        o = op(name)
        checked = o.validate(dict(args or {}), strict=strict)
        fn = getattr(self, o.fn)
        with _translate():
            return await fn(**checked, **o.fixed, **context)

    # ---- helpers ----------------------------------------------------------------------------
    def _task(self, task_id: str) -> Any:
        t = self.engine.store.task(task_id)
        if t is None:
            raise _not_found("task", task_id)
        return t

    def _refresh(self) -> None:
        if self.local:
            self.engine.refresh()

    def caps_view(self, caps: Any) -> dict[str, Any] | None:
        """A backend's capabilities for the UI: every field, plus the features it lacks and why that matters."""
        from .doctor import capability_gaps
        return None if caps is None else {**caps.as_dict(), "unavailable": capability_gaps(caps)}

    def agent_caps(self, agent: Any) -> Any:
        """``engine.capabilities_for`` that never breaks a page: a profile that can't be built counts as unknown."""
        try:
            return self.engine.capabilities_for(agent)
        except (ValueError, TypeError, KeyError):
            return None

    def snapshot(self) -> dict[str, Any]:
        """The board (``project.status``)."""
        engine = self.engine
        self._refresh()
        snap = label_costs(engine, evidence.add_summaries(engine, engine.snapshot()))
        snap["api_version"] = API_VERSION
        # capabilities of each agent a task names ("" = the default backend), for take-over links outside the task page
        keys = {""} | {str(t.get("agent") or "") for t in snap.get("tasks", [])}
        snap["agent_capabilities"] = {k: self.caps_view(self.agent_caps(k)) for k in sorted(keys)}
        # the four kinds of evidence (T20), for tasks that reached a gate or have a reviewer or human checks
        by_task: dict[str, list[dict[str, Any]]] = {}
        for mop in engine.store.merge_ops():
            by_task.setdefault(mop["task_id"], []).append(mop)
        for d in snap.get("tasks", []):
            t = engine.store.task(d["id"])
            if t is None:
                continue
            ops = by_task.get(t.id, [])
            if not (ops or engine.reviewer_applies(t) or any(c.get("kind") == "human" for c in t.acceptance or [])):
                continue
            try:
                d["gates"] = task_gates(engine, t, ops=ops)
            except Exception:  # noqa: BLE001 - one odd task must not break the board
                log.exception("gates for %s", t.id)
        snap["integration"] = {"enabled": engine.integrator.enabled(),
                               "failed": sum(1 for o in by_task.get(INTEGRATION_ID, [])
                                             if o["kind"] == "integration" and o["finished_at"]
                                             and o["state"] != "COMPLETED"),
                               "queued": len(engine.integrator.queue()) if engine.integrator.enabled() else 0,
                               "paused": engine.integrator.paused() if engine.integrator.enabled() else False}
        return snap

    def inbox_rows(self, items: list[Any]) -> list[dict[str, Any]]:
        """Inbox items with their task, triage, link group and (for a plan review) the proposed tasks."""
        engine = self.engine
        tasks = {t.id: t for t in engine.store.tasks()}
        triage = engine.inbox_triage()
        groups = engine.store.inbox_link_groups()
        out = []
        for i in items:
            d = i.to_dict()
            t = tasks.get(i.task_id)
            d["task"] = {"id": t.id, "title": t.title, "kind": str(t.kind), "status": str(t.status)} if t else None
            d["triage"] = triage.get(i.id)
            g = groups.get(i.id, 0)
            d["link_group"] = g
            d["links"] = sorted(x for x, xg in groups.items() if g and xg == g and x != i.id)
            if i.open and i.type == InboxType.REVIEW and i.payload.get("drafts"):
                # T23: the proposed tasks as they stand, so a person can accept, edit or reject each one
                d["draft_tasks"] = [{k: getattr(dt, k) if k not in ("kind", "status") else str(getattr(dt, k))
                                     for k in ("id", "title", "kind", "status", "body", "depends_on", "estimate",
                                               "scope")}
                                    for dt in (tasks.get(x) for x in i.payload["drafts"])
                                    if dt is not None and dt.status == Status.DRAFT]
            out.append(d)
        return out

    # ---- reads ------------------------------------------------------------------------------
    async def project_ping(self) -> dict[str, Any]:
        return {"api_version": API_VERSION, "version": __version__, "repo": str(self.engine.repo)}

    async def project_status(self) -> dict[str, Any]:
        return self.snapshot()

    async def api_schema(self) -> dict[str, Any]:
        return openapi()

    async def project_export(self, task: str = "", transcripts: bool = False) -> dict[str, Any]:
        """The export (T54; shape fixed by .workgang/reviews/T51.md section 3): the board, open inbox items and, per
        task, its events, runs, merge operations and evidence. Secrets are always redacted (the store's redactor,
        which knows the config's and the environment's secrets, then the generic rules) and prompt bodies replaced
        by their size and a hash; transcripts only on request."""
        engine = self.engine
        if task:
            self._task(task)
        status = self.snapshot()
        status["config"] = redact(status.get("config") or {})
        current = getattr(engine.store.redactor, "redactor", None)
        red = current() if current else None

        def build() -> dict[str, Any]:
            store = engine.store
            doc = timeline.export(store, task or None, prompts=False, redactor=red)
            by_task: dict[str, list[dict[str, Any]]] = {}
            project_events = []
            for e in doc["events"]:
                if not transcripts and e.get("type") in timeline.TRANSCRIPT_TYPES:
                    continue
                if e.get("task_id"):
                    by_task.setdefault(str(e["task_id"]), []).append(e)
                else:
                    project_events.append(e)
            boards = {d["id"]: d for d in status.get("tasks", [])}
            rows = []
            for t in store.tasks():
                if task and t.id != task:
                    continue
                rows.append({"task": boards.get(t.id) or t.to_dict(), "events": by_task.get(t.id, []),
                             "runs": store.runs(limit=10_000, task_id=t.id), "merge_ops": store.merge_ops(t.id),
                             "evidence": store.evidence(t.id)})
            return {"project_events": [] if task else project_events, "tasks": rows}

        body = await asyncio.to_thread(build)
        out = {"format": "workgang-export", "api_version": API_VERSION, "workgang_version": __version__,
               "exported_at": timeline.rfc3339(time.time()), "task": task or None,
               "redacted": True, "prompts": "redacted", "transcripts": "included" if transcripts else "left out",
               "status": status, "inbox": self.inbox_rows(engine.store.inbox(open_only=True)), **body}
        return redact_export(out, prompts=False, redactor=red)

    async def tasks_list(self, status: list[str] | None = None, plan: str = "", kind: str = "") -> dict[str, Any]:
        self._refresh()
        snap = label_costs(self.engine, evidence.add_summaries(self.engine, self.engine.snapshot()))
        return {"items": [t for t in snap["tasks"] if (not status or t["status"] in status)
                          and (not plan or t["plan_id"] == plan) and (not kind or t["kind"] == kind)]}

    async def task_detail(self, task_id: str) -> dict[str, Any]:
        """Everything the task page shows (the legacy ``GET /api/tasks/{id}``)."""
        engine = self.engine
        t = self._task(task_id)
        d = engine.task_detail(task_id)
        d["task"].update(ledger.cost_label(d["runs"]) if len(d["runs"]) < 100 else task_cost_label(engine, task_id))
        d["acceptance"] = evidence.task_report(engine, t)
        d["capabilities"] = self.caps_view(self.agent_caps(t))
        d["gates"] = task_gates(engine, t, full=True, report=d["acceptance"], events=d["events"])
        d["security"] = effective_security(engine, t)    # T35: env var names only, never values
        return d

    async def tasks_get(self, task_id: str, events: int = 50) -> dict[str, Any]:
        d = await self.task_detail(task_id)
        evs = d["events"][-max(0, events):] if events else []
        d["events"] = {"items": evs, "next_after": evs[-1]["id"] if evs else None}
        d["merge_ops"] = self.engine.store.merge_ops(task_id)
        d["evidence"] = self.engine.store.evidence(task_id)
        return d

    async def tasks_events(self, task_id: str, after: int = 0, limit: int = EVENTS_LIMIT_DEFAULT) -> dict[str, Any]:
        self._task(task_id)
        limit = max(1, min(int(limit), EVENTS_LIMIT_MAX))
        items = self.engine.store.events(task_id, after=after, limit=limit)
        return {"items": items, "next_after": items[-1]["id"] if len(items) == limit else None}

    async def tasks_timeline(self, task_id: str, after: int = 0, all: bool = False) -> dict[str, Any]:  # noqa: A002
        self._task(task_id)
        records = await asyncio.to_thread(timeline.timeline, self.engine.store, task_id, transcript=all, after=after)
        return {"task_id": task_id, "events": records}

    async def tasks_timeline_export(self, task_id: str, include_prompts: bool = False) -> dict[str, Any]:
        """The redacted JSON export of a task's events (prompt bodies only with ``include_prompts``)."""
        self._task(task_id)
        current = getattr(self.engine.store.redactor, "redactor", None)
        return await asyncio.to_thread(timeline.export, self.engine.store, task_id, prompts=include_prompts,
                                       redactor=current() if current else None)

    async def tasks_diff(self, task_id: str) -> dict[str, Any]:
        self._task(task_id)
        return {"task_id": task_id, "diff": await asyncio.to_thread(self.engine.git.diff, task_id)}

    async def tasks_review_doc(self, task_id: str, path: str) -> dict[str, Any]:
        return {"task_id": task_id, "path": path, "text": self.engine.read_review(task_id, path)}

    async def evidence_log(self, task_id: str, evidence_id: int) -> str:
        """The full log of one evidence row (T15 keeps it in the gitignored ``.workgang/evidence/``)."""
        engine = self.engine
        row = next((x for x in engine.store.evidence(task_id) if x["id"] == evidence_id), None)
        if row is None:
            raise _not_found("evidence", evidence_id)
        root = (engine.repo / ".workgang" / evidence.EVIDENCE_DIR).resolve()
        path = (engine.repo / row["log_path"]).resolve() if row["log_path"] else None
        if path is None or not path.is_relative_to(root) or not path.is_file():
            # no log file (a person's verdict, or a log that could not be written): the inline tail is all there is
            return row["output"] or ""
        # redacted again on the way out (T126): logs written before redaction at write time hold secrets
        return evidence.redact_text(engine.store, path.read_text(encoding="utf-8", errors="replace"))

    async def integration_file(self, op_id: str, name: str) -> str:
        """A file kept with an integration candidate: a check's log or ``candidate.json``."""
        mop = self.engine.store.merge_op(op_id)
        folder = _integration_log_dir(self.engine, op_id).resolve() if mop and mop["kind"] == "integration" else None
        path = (folder / name).resolve() if folder else None
        if path is None or path.parent != folder or not path.is_file():
            raise ServiceError("not_found", f"no file {name} for candidate {op_id}", {"kind": "file", "id": name})
        return evidence.redact_text(self.engine.store, path.read_text(encoding="utf-8", errors="replace"))

    async def events_recent(self, limit: int = 100) -> dict[str, Any]:
        return {"items": self.engine.store.recent_events(max(1, min(int(limit), EVENTS_LIMIT_MAX)))}

    async def inbox_list(self, all: bool = False) -> dict[str, Any]:  # noqa: A002
        self._refresh()
        return {"items": self.inbox_rows(self.engine.store.inbox(open_only=not all))}

    async def inbox_get(self, item_id: int) -> dict[str, Any]:
        item = self.engine.store.inbox_item(item_id)
        if item is None:
            raise _not_found("inbox item", item_id)
        return self.inbox_rows([item])[0]

    async def notes_list(self, plan: str = "", task: str = "", limit: int = 300) -> dict[str, Any]:
        return {"items": self.engine.store.notes(task_id=task or None, plan_id=plan or None, limit=limit)}

    async def settings_get(self) -> dict[str, Any]:
        engine = self.engine
        # Secrets (server.token, webhook URLs, keys) never leave: config is redacted, and no operation writes config,
        # so the redacted values can't come back and replace the real ones.
        return {"mode": str(engine.mode), "max_parallel": engine.max_parallel, "paused_until": engine.paused_until,
                "config": redact(engine.config.data),
                "token_set": bool(self.token_set or engine.config.get("server.token")),
                "config_path": str(engine.config.path), "granted_permissions": engine.granted_patterns()}

    async def caps_get(self) -> dict[str, Any]:
        e = self.engine
        return {"caps": {m: e.caps_status(m) for m in ("attended", "unattended")},
                "session_budget_usd": e.session_budget_usd}

    async def ledger_costs(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.engine.ledger_summary)

    async def ledger_commits(self, limit: int = 300) -> dict[str, Any]:
        items = self.engine.ledger_commits(limit)
        merges = [e for e in items if e.get("type") == "merge"]
        if merges:            # a merge's cost_usd is its task's total: label it like the task's (T44)
            by_task: dict[str, list[dict[str, Any]]] = {}
            for r in self.engine.store.runs(limit=100_000):
                by_task.setdefault(r["task_id"], []).append(r)
            for e in merges:
                e.update(ledger.cost_label(by_task.get(e.get("task_id") or "", [])))
        return {"items": items}

    async def metrics_get(self, goal: str = "", since: str = "") -> dict[str, Any]:
        when = metrics.parse_since(since or None)
        return await asyncio.to_thread(metrics.metrics, self.engine.store, goal=goal or None, since=when)

    async def rollback_points(self) -> dict[str, Any]:
        return {"items": await asyncio.to_thread(self.engine.git.rollback_tags)}

    async def doctor_run(self) -> dict[str, Any]:
        from .doctor import run_checks
        checks = await asyncio.to_thread(run_checks, self.engine.repo, self.engine.config)
        return {"items": [c.to_dict() for c in checks]}

    async def agents_list(self) -> dict[str, Any]:
        """Configured agents (the default backend, each ``[agents.<name>]`` profile, the reviewer) with their
        capabilities, as the engine resolves them."""
        from .runner import default_backend_name
        from .runner.capabilities import FIELDS
        engine = self.engine
        default = default_backend_name(engine.config)
        profiles = [n for n, p in (engine.config.get("agents") or {}).items() if isinstance(p, dict)]
        rows: list[dict[str, Any]] = []
        if default not in profiles:
            rows.append({"name": default, "key": "", "profile": False, "default": True,
                         "capabilities": self.caps_view(self.agent_caps(""))})
        for n in profiles:
            caps = self.agent_caps(n)
            rows.append({"name": n, "key": n, "profile": True, "default": n == default,
                         "capabilities": self.caps_view(caps), "error": "" if caps else f"agent '{n}' can't be built"})
        reviewer: dict[str, Any] = {"name": str(engine.config.get("gate.reviewer_agent") or "").strip() or default,
                                    "on": bool(engine.config.get("gate.reviewer")), "error": ""}
        try:
            engine.reviewer_backend()
        except (ValueError, TypeError, KeyError) as e:
            reviewer["error"] = str(e)
        return {"default": default, "reviewer": reviewer, "agents": rows,
                "fields": {k: {"meaning": m.replace("**", ""), "effect": e} for k, (m, e) in FIELDS.items()}}

    async def integration_get(self) -> dict[str, Any]:
        return integration_overview(self.engine)

    async def grants_list(self, all: bool = False, task: str = "") -> dict[str, Any]:  # noqa: A002
        return {"items": self.engine.list_grants(include_inactive=all, task_id=task or None)}

    # ---- writes -----------------------------------------------------------------------------
    async def goals_create(self, title: str, body: str = "", auto_plan: bool = True) -> dict[str, Any]:
        return self.engine.create_goal(title, body, auto_plan=auto_plan).to_dict()

    async def plans_create(self, goal_id: str, title: str, body: str = "", with_planner: bool = True,
                           scope: list[str] | None = None) -> dict[str, Any]:
        if not any(g.id == goal_id for g in self.engine.store.goals()):
            raise _not_found("goal", goal_id)
        return self.engine.create_plan(goal_id, title, body, with_planner, scope=scope or None).to_dict()

    async def plans_edit(self, plan_id: str, **fields: Any) -> dict[str, Any]:
        if self.engine.store.plan(plan_id) is None:
            raise _not_found("plan", plan_id)
        return self.engine.edit_plan(plan_id, **fields).to_dict()

    async def tasks_create(self, plan_id: str, title: str, kind: str = "build", body: str = "",
                           depends_on: list[str] | None = None, estimate: float = 1.0, priority: int = 0,
                           scope: list[str] | None = None, model: str = "", effort: str = "", agent: str = "",
                           deadline: str = "", acceptance: Any = None, sizing: Any = None, produces: Any = None,
                           consumes: Any = None) -> dict[str, Any]:
        if self.engine.store.plan(plan_id) is None:
            raise _not_found("plan", plan_id)
        t = self.engine.create_task(plan_id, title, kind, body, list(depends_on or []), float(estimate),
                                    int(priority), scope=scope or None, model=model, effort=effort, agent=agent,
                                    deadline=deadline, acceptance=acceptance or None, sizing=sizing or None,
                                    produces=produces or None, consumes=consumes or None)
        return t.to_dict()

    async def tasks_edit(self, task_id: str, **fields: Any) -> dict[str, Any]:
        self._task(task_id)
        if not fields:
            raise ServiceError("bad_request", f"nothing to change; give any of {', '.join(TASK_FIELDS)}")
        return self.engine.edit_task(task_id, **fields).to_dict()

    async def tasks_action(self, task_id: str, action: str, text: str = "") -> dict[str, Any]:
        t = self._task(task_id)
        if action == "retry" and t.id in self.engine.running:
            raise ServiceError("conflict", f"{task_id} is running", {"id": task_id})
        return (await self.engine.task_action(task_id, action, text)).to_dict()

    async def tasks_message(self, task_id: str, text: str) -> dict[str, Any]:
        """Send text to a task's session now, or queue it for its next one (the legacy ``/message`` route)."""
        self._task(task_id)
        return {"delivery": self.engine.send_message(task_id, text)}

    async def tasks_broadcast(self, text: str, task_ids: list[str] | None = None) -> dict[str, Any]:
        return {"sent": self.engine.broadcast(text, task_ids or None)}

    async def tasks_comment(self, task_id: str, body: str, quote: str = "") -> dict[str, Any]:
        self._task(task_id)
        return self.engine.store.add_comment(task_id, body, quote)

    async def checks_waive(self, task_id: str, check_id: str, reason: str, by: Any = "") -> dict[str, Any]:
        t = self._task(task_id)
        row = await self.engine.waive_check(task_id, check_id, reason, by=by)
        return {"ok": True, "waiver": row, "acceptance": self.engine.acceptance_status(task_id),
                "report": evidence.task_report(self.engine, self.engine.store.task(task_id) or t)}

    async def takeover_end(self, task_id: str, action: str = "resume", text: str = "") -> dict[str, Any]:
        self._task(task_id)
        return (await self.engine.takeover_end(task_id, action, text)).to_dict()

    async def inbox_respond(self, item_id: int, response: dict[str, Any], apply_to: list[int] | None = None,
                            standing: str = "", actor: str = "user") -> dict[str, Any]:
        item = self.engine.store.inbox_item(item_id)
        if item is None:
            raise _not_found("inbox item", item_id)
        if not item.open:
            raise ServiceError("conflict", f"inbox item {item_id} is already answered", {"id": item_id})
        return await self.engine.respond(item_id, response, apply_to=list(apply_to or []), standing=standing,
                                         actor=actor)

    async def inbox_link(self, items: list[int]) -> dict[str, Any]:
        return {"ok": True, "items": self.engine.link_inbox(items)}

    async def inbox_unlink(self, item_id: int) -> dict[str, Any]:
        return {"ok": True, "items": self.engine.unlink_inbox(item_id)}

    def _open_review(self, task_id: str) -> Any:
        items = [i for i in self.engine.store.inbox(task_id=task_id) if i.type == InboxType.REVIEW and i.open]
        if not items:
            raise ServiceError("no_open_item", f"{task_id} has no open review", {"task_id": task_id})
        if len(items) > 1:
            raise ServiceError("ambiguous", f"{task_id} has {len(items)} open reviews; answer one in the inbox",
                               {"candidates": [i.id for i in items]})
        return items[0]

    async def reviews_decide(self, task_id: str, verdict: str, text: str = "", actor: str = "user") -> dict[str, Any]:
        """Find the task's open review item and answer it with ``verdict``."""
        self._task(task_id)
        item = self._open_review(task_id)
        out = await self.inbox_respond(item.id, {"verdict": verdict, "text": text}, actor=actor)
        return {**out, "item_id": item.id, "task_id": task_id}

    def _planner(self, plan_id: str) -> str:
        """The plan's planning task whose proposed tasks wait for review."""
        engine = self.engine
        if engine.store.plan(plan_id) is None:
            raise _not_found("plan", plan_id)
        found = [t.id for t in engine.store.tasks()
                 if t.plan_id == plan_id and t.kind == Kind.PLAN and engine._drafts_of(t.id)
                 and any(i.type == InboxType.REVIEW for i in engine.store.inbox(task_id=t.id))]
        if not found:
            raise ServiceError("no_open_item", f"plan {plan_id} has no proposed tasks waiting for review",
                               {"plan_id": plan_id})
        if len(found) > 1:
            raise ServiceError("ambiguous", f"plan {plan_id} has several planning tasks waiting: {', '.join(found)}",
                               {"candidates": found})
        return found[0]

    async def plans_approve(self, plan_id: str, text: str = "") -> dict[str, Any]:
        return await self.reviews_decide(self._planner(plan_id), "approve", text)

    async def plans_reject(self, plan_id: str, text: str = "") -> dict[str, Any]:
        return await self.reviews_decide(self._planner(plan_id), "reject", text)

    def _mode_view(self) -> dict[str, Any]:
        e = self.engine
        return {"mode": str(e.mode), "max_parallel": e.max_parallel, "paused_until": e.paused_until}

    async def project_set_mode(self, mode: str) -> dict[str, Any]:
        self.engine.set_mode(Mode(mode))
        return self._mode_view()

    async def project_pause(self) -> dict[str, Any]:
        return await self.project_set_mode("paused")

    async def project_clear_pause(self) -> dict[str, Any]:
        """Clear a rate-limit pause (``paused_until``) so sessions may start again."""
        self.engine.store.set_setting("paused_until", 0.0)
        self.engine.poke()
        return self._mode_view()

    async def project_resume(self, mode: str = "attended") -> dict[str, Any]:
        self.engine.set_mode(Mode(mode))
        return await self.project_clear_pause()

    async def project_set_parallel(self, max_parallel: int) -> dict[str, Any]:
        if max_parallel < 1:
            raise ServiceError("bad_request", "max_parallel must be at least 1", {"field": "max_parallel"})
        self.engine.set_max_parallel(max_parallel)
        return self._mode_view()

    async def caps_update(self, mode: str = "", max_tasks: int | None = None, max_usd: float | None = None,
                          session_budget_usd: float | None = None) -> dict[str, Any]:
        if mode:
            self.engine.set_caps(mode, max_tasks, max_usd)
        if session_budget_usd is not None:
            self.engine.set_session_budget(float(session_budget_usd))
        return await self.caps_get()

    async def caps_reset(self, mode: str) -> dict[str, Any]:
        self.engine.reset_caps(mode)
        return {"caps": self.engine.caps_status(mode)}

    async def rollback_run(self, task_id: str) -> dict[str, Any]:
        self._task(task_id)
        return {"reopened": await self.engine.rollback(task_id)}

    async def prs_poll(self) -> dict[str, Any]:
        await self.engine.poll_prs(force=True)
        return {"ok": True}

    async def grants_revoke(self, grant_id: int, by: str = "", reason: str = "") -> dict[str, Any]:
        return {"ok": True, "grant": self.engine.revoke_grant(grant_id, by=by, reason=reason)}


# ==== clients ==================================================================================
class Client(Protocol):
    def call(self, name: str, args: dict[str, Any] | None = None, **context: Any) -> Any: ...


class LocalClient:
    """The operations in this process, on an engine opened for the purpose (no background loop). ``wait`` lets work
    an answer started (a merge, say) finish before ``call`` returns, as the CLI always did."""

    served = False

    def __init__(self, engine: Any | Callable[[], Any], wait: bool = True) -> None:
        self._engine = engine
        self._service: Service | None = None
        self.wait = wait

    @property
    def service(self) -> Service:
        if self._service is None:
            e = self._engine() if callable(self._engine) else self._engine
            self._service = Service(e, local=True)
        return self._service

    def call(self, name: str, args: dict[str, Any] | None = None, **context: Any) -> Any:
        svc = self.service

        async def go() -> Any:
            try:
                return await svc.call(name, args, **context)
            finally:
                if self.wait:
                    await asyncio.gather(*list(getattr(svc.engine, "inflight", ())), return_exceptions=True)

        return asyncio.run(go())


class HttpClient:
    """A running ``workgang serve``, over ``/api/v1``. ``key`` is the control key changes need (T34)."""

    served = True

    def __init__(self, base: str, token: str = "", key: str = "", timeout: float = 60) -> None:
        self.base = base.rstrip("/")
        self.token = token
        self.key = key
        self.timeout = timeout
        # never send localhost traffic through an HTTP(S) proxy from the environment
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method: str, path: str, body: Any = None, timeout: float | None = None) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.token or self.key:
            req.add_header("X-Workgang-Token", self.token or self.key)
        try:
            with self.opener.open(req, timeout=timeout or self.timeout) as r:
                raw = r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                err = json.loads(raw).get("error", raw)
            except (ValueError, AttributeError):
                err = raw
            if isinstance(err, dict):
                raise ServiceError(str(err.get("code") or "internal"), str(err.get("message") or ""),
                                   err.get("details") or {}) from None
            raise ServiceError.from_status(e.code, str(err)) from None
        except OSError as e:
            raise ServiceError("server_not_running", f"could not reach workgang serve at {self.base}: {e}") from None
        try:
            return json.loads(raw)
        except ValueError:
            return raw

    def call(self, name: str, args: dict[str, Any] | None = None, **context: Any) -> Any:
        o = op(name)
        args = {k: v for k, v in (args or {}).items() if v is not None}
        path = o.path
        for p in o.path_params:
            if p not in args:
                raise ServiceError("bad_request", f"missing field(s) for {name}: {p}", {"field": p})
            path = path.replace("{" + p + "}", urllib.parse.quote(str(args.pop(p)), safe=""))
        path = "/api/v1" + path
        if o.method == "GET":
            q = {k: ",".join(map(str, v)) if isinstance(v, list) else ("1" if v is True else "0" if v is False else v)
                 for k, v in args.items()}
            return self.request("GET", path + (f"?{urllib.parse.urlencode(q)}" if q else ""))
        return self.request(o.method, path, args)

    def alive(self, repo: Path | None = None) -> bool:
        """The server answers, and (given ``repo``) serves that project rather than another on the same port."""
        try:
            info = self.request("GET", "/api/v1/ping", timeout=1.5)
        except ServiceError:
            return False
        if not isinstance(info, dict):
            return False
        if repo is None:
            return True
        try:
            return Path(str(info.get("repo") or "")).resolve() == Path(repo).resolve()
        except OSError:
            return False


def server_url(repo: Path, host: str = "", port: int = 0) -> tuple[str, str]:
    """The base URL and token of the project's server, from its config (or the given bind address)."""
    from .config import Config
    cfg = Config.load(repo)
    host = str(host or cfg.get("server.host", "127.0.0.1") or "127.0.0.1")
    if host in ("0.0.0.0", "::", "", "localhost"):
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = int(port or cfg.get("server.port", 8765) or 8765)
    from .webauth import client_token
    return f"http://{host}:{port}", client_token()     # never server.token from the committed config (H5)


def connect(repo: Path, engine: Any | Callable[[], Any], *, wait: bool = True) -> HttpClient | LocalClient:
    """The project's running ``workgang serve`` when there is one (it holds the live sessions and the merge lock),
    else a local engine (``engine``: an Engine or a function that opens one). Decision T51 2(a)."""
    from .backup import serve_running
    info = serve_running(repo) if (repo / ".workgang" / "config.toml").is_file() else None
    if info is not None:
        client = HttpClient(*server_url(repo, str(info.get("host") or ""), int(info.get("port") or 0)),
                            key=os.environ.get("WORKGANG_CONTROL_KEY", ""))
        if client.alive(repo):
            return client
    return LocalClient(engine, wait=wait)


def call_with_fallback(client: HttpClient | LocalClient, name: str, args: dict[str, Any] | None,
                       engine: Any | Callable[[], Any], warn: Callable[[str], None] | None = None) -> Any:
    """``client.call``; when a running server refuses a change for want of its control key (T34) and none was
    given, act on the project directly as before T52, after a warning."""
    try:
        return client.call(name, args)
    except ServiceError as e:
        if not (isinstance(client, HttpClient) and e.code == "unauthorised" and not client.key
                and not op(name).read_only):
            raise
    if warn:
        warn("workgang serve needs its control key for changes (set WORKGANG_CONTROL_KEY to the key it printed); "
             "acting on the project directly instead")
    return LocalClient(engine).call(name, args)
