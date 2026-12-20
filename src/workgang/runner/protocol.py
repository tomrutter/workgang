"""The agent backend protocol (review T38, sections 2 and 3).

The engine talks to every coding agent through these types and nothing else:

* ``AgentBackend`` starts, resumes and summarises sessions (one backend per agent profile).
* ``Session`` is one run of a backend: a stream of normalised ``SessionEvent``s that ends with exactly one
  terminal event (``completed``, ``failed`` or ``interrupted``), plus live messages and interrupts.
* ``Host`` is the engine side, passed in by the engine (T38 decision 1A). Anything that needs an answer
  (a tool permission, a question for the user, a Workgang verb such as ``complete_task``) goes through it
  and the backend awaits the answer inline. Events are output only: a pure record.
* ``SessionSpec`` is everything the engine decides about a run. It carries no ``config``: a backend gets
  its own settings when it is constructed.

``StreamSession`` is the shared implementation of ``Session``: a backend writes a producer coroutine that
emits events, and ``drive`` is the supervision loop (stall and task timeouts, T38 "supervision moves to
the engine") that both the engine and the ``Runner.run`` adapter use.

``Capabilities`` (T40) are what the engine decides from instead of the backend's type. Later tasks: T41 adds
the conformance suite and the "no backend branching" lint, T43 turns ``Usage`` into ledger columns.
"""
from __future__ import annotations

import asyncio
import dataclasses
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Literal, Protocol, runtime_checkable

from ..models import Task
from .base import Mailbox

SessionRef = str        # opaque backend session id; "" until the session has started

# ---- normalised events (section 3) -------------------------------------------------------------------
STARTED, PROGRESS, TOOL_REQUESTED = "started", "progress", "tool_requested"
PERMISSION_REQUIRED, USER_QUESTION, USAGE = "permission_required", "user_question", "usage"
COMPLETED, FAILED, INTERRUPTED = "completed", "failed", "interrupted"
EVENTS = (STARTED, PROGRESS, TOOL_REQUESTED, PERMISSION_REQUIRED, USER_QUESTION, USAGE, COMPLETED, FAILED,
          INTERRUPTED)
TERMINAL = frozenset({COMPLETED, FAILED, INTERRUPTED})
PROGRESS_KINDS = ("text", "thinking", "output", "tool_result", "message_delivered", "nudge", "rate_limit_warning")
FAILURE_CODES = ("rate_limited", "budget_exceeded", "auth", "stalled", "timeout", "crashed", "no_signal",
                 "backend_error", "network", "session_not_found")
# Failures that say nothing about the task's work (T10): the engine parks or retries them without using a fix attempt.
# ``auth``: the agent's sign-in expired or was refused; ``rate_limited``: a usage or rate limit (``retry_at`` when it
# resets); ``network``: the connection to the model dropped; ``session_not_found``: a resume of a session the agent has
# no transcript for (the engine starts a fresh one, T9).
ENVIRONMENT_FAILURES = frozenset({"auth", "rate_limited", "network", "session_not_found"})
SIGNALS = ("complete", "review", "blocked", "question", "permission", "verdict", "none")
TOOL_CATEGORIES = ("read", "write", "exec", "web", "mcp", "workgang", "other")
INTERRUPTED_BY = ("user", "takeover", "watchdog", "shutdown")
ROLES = ("task", "reviewer", "handoff")

# Workgang verbs a session can signal through Host.signal; the first five end the session's turn
SIGNAL_KINDS = ("complete", "review", "blocked", "question", "verdict", "propose", "note")

# T38 decision 2: transcript events keep their type names; lifecycle events are stored as type "session"
PROGRESS_TYPES = {"text": "assistant", "output": "assistant", "thinking": "thinking", "tool_result": "tool_result",
                  "message_delivered": "mail_delivered", "nudge": "nudge"}
SESSION_TYPE = "session"


@dataclass(frozen=True)
class SessionEvent:
    event: str
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def terminal(self) -> bool:
        return self.event in TERMINAL


def record(ev: SessionEvent) -> tuple[str, dict[str, Any]]:
    """How an event is stored (T38 decision 2): ``(type, data)`` for ``Store.emit`` with ``actor = backend``.

    ``progress`` and ``tool_requested`` keep today's transcript type names (``assistant``, ``thinking``,
    ``tool_use``, ``tool_result``, ``mail_delivered``, ``nudge``) and data shapes, so the UI, the timeline and
    redaction keep working. Everything else is ``type = "session"`` with ``data.event``."""
    p = dict(ev.payload)
    if ev.event == PROGRESS and p.get("kind") in PROGRESS_TYPES:
        kind = p.pop("kind")
        return PROGRESS_TYPES[kind], p
    if ev.event == TOOL_REQUESTED:
        return "tool_use", {"id": p.get("id", ""), "name": p.get("native") or p.get("tool", ""),
                            "summary": p.get("summary", ""), "input": p.get("input", {}),
                            "tool": p.get("tool", ""), "category": p.get("category", "other"),
                            "decision": p.get("decision", "n/a")}
    if ev.event == USAGE and isinstance(p.get("turn"), dict):
        p["turn"] = {k: v for k, v in p["turn"].items() if k != "text"}   # the model's words go in `completed`
    return SESSION_TYPE, {"event": ev.event, **p}


# ---- usage (section 7; T43 turns it into ledger columns) ----------------------------------------------
@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    context_tokens: int = 0          # prompt size of the last model call
    turns: int = 0
    cost_usd: float | None = None    # None = unknown (the backend reports no cost)
    cost_source: Literal["backend", "estimated", "none"] = "none"
    model: str = ""
    wall_s: float = 0.0
    backend: str = ""                # the backend that ran the session (set by StreamSession)
    auth_mode: str = ""              # how it signed in, when the backend knows ("local": nothing is billed)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Summary:
    text: str
    cost_usd: float | None = None


# ---- capabilities (T38 section 4, T40) ----------------------------------------------------------------
USAGE_FIELDS = ("tokens", "cost", "context", "turns")
SECURITY_PROFILES = ("trusted-local", "restricted", "sandboxed")
_CHOICES: dict[str, tuple[str, ...]] = {
    "live_messages": ("tool_boundary", "turn_end", "none"),
    "workgang_tools": ("native", "markers"),
    "tool_gating": ("per_call", "none"),
    "transcript": ("structured", "lines", "final"),
    "interrupt": ("graceful", "kill"),
    "budget_enforcement": ("backend", "host", "none"),
    "session_identity": ("at_start", "at_exit", "none"),
}


@dataclass(frozen=True)
class Capabilities:
    """What a backend can do, declared statically per agent profile. The engine decides from these, never from
    the backend's type: each field replaces one branch on backend type (T38 section 5; see
    ``docs/models-and-agents.md`` for the rule each one drives). The defaults describe a full-featured backend."""
    resume: bool = True              # resume(): continue a session; else every run is a fresh, fully briefed start
    summarise: bool = True           # summarise(): handoff summaries; else handoffs use the branch's git log
    live_messages: Literal["tool_boundary", "turn_end", "none"] = "tool_boundary"   # none: queued for the next run
    live_questions: bool = True      # can wait on Host.ask mid-run; else a question ends the run (parked)
    workgang_tools: Literal["native", "markers"] = "native"    # MCP tools, or WORKGANG-RESULT lines at exit
    tool_gating: Literal["per_call", "none"] = "per_call"      # Host.check_tool before each call (permissions)
    transcript: Literal["structured", "lines", "final"] = "structured"   # event streaming granularity
    interrupt: Literal["graceful", "kill"] = "kill"            # how a run is cancelled
    usage: frozenset[str] = frozenset({"cost", "context", "turns"})      # subset of USAGE_FIELDS it reports
    budget_enforcement: Literal["backend", "host", "none"] = "backend"   # who stops a run at its USD budget
    reviewer: bool = True            # can run read-only and submit a review verdict (gate.reviewer_agent)
    takeover: bool = True            # takeover_argv() gives an interactive resume command
    efforts: tuple[str, ...] = ()    # effort values it accepts; () = it ignores effort
    security_profiles: frozenset[str] = frozenset({"trusted-local"})     # T33 profiles it can run under
    session_identity: Literal["at_start", "at_exit", "none"] = "at_start"   # when its session id is known
    model_selection: bool = True     # honours SessionSpec.model; else the agent's own default model
    worktree: bool = True            # runs in any directory (a per-task git worktree)

    def __post_init__(self) -> None:
        for name, allowed in _CHOICES.items():
            if getattr(self, name) not in allowed:
                raise ValueError(f"capability {name} must be one of {', '.join(allowed)}, not {getattr(self, name)!r}")
        object.__setattr__(self, "usage", frozenset(self.usage))
        object.__setattr__(self, "security_profiles", frozenset(self.security_profiles))
        object.__setattr__(self, "efforts", tuple(self.efforts))
        if not self.usage <= set(USAGE_FIELDS):
            raise ValueError(f"capability usage must be a subset of {', '.join(USAGE_FIELDS)}")
        if not self.security_profiles <= set(SECURITY_PROFILES):
            raise ValueError(f"capability security_profiles must be a subset of {', '.join(SECURITY_PROFILES)}")

    @property
    def handoff_summaries(self) -> bool:
        """Handoffs ask the old session for a summary only when it can be resumed and summarised (T38 section 4)."""
        return self.resume and self.summarise

    @property
    def reports_cost(self) -> bool:
        return "cost" in self.usage

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in asdict(self).items():
            out[k] = sorted(v) if isinstance(v, (set, frozenset)) else list(v) if isinstance(v, tuple) else v
        return out

    def replace(self, **changes: Any) -> "Capabilities":
        """A copy with some fields changed (profile overrides, limited test backends)."""
        return dataclasses.replace(self, **changes)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], base: "Capabilities | None" = None) -> "Capabilities":
        """Capabilities from a TOML/JSON table, over ``base``; unknown keys are refused."""
        known = {f.name for f in dataclasses.fields(cls)}
        bad = sorted(set(raw) - known)
        if bad:
            raise ValueError(f"unknown capability {', '.join(bad)}")
        return dataclasses.replace(base or cls(), **raw)


class BackendError(RuntimeError):
    pass


# ---- classifying failures (T10) -----------------------------------------------------------------------
# What agents and their APIs say, matched case-insensitively. Backends call ``classify_failure`` on an error's text
# (with the HTTP status when they have one) so that the engine gets a structured code, not a message to guess from.
_FAILURE_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("session_not_found", ("no conversation found", "session not found", "unknown session", "no such session",
                           "invalid session id")),
    ("auth", ("authentication_error", "authentication failed", "invalid api key", "invalid x-api-key",
              "oauth token has expired", "token has expired", "token expired", "please run /login", "not logged in",
              "login required", "unauthorized", "invalid bearer token", "credentials have expired",
              "permission_error: invalid", "invalid authentication credentials", "unauthenticated",
              "refresh token has expired", "sign in again")),
    ("rate_limited", ("usage limit", "rate limit", "rate_limit", "overloaded", "limit reached", "too many requests",
                      "quota exceeded", "hit your limit", "resource_exhausted", "resource has been exhausted",
                      "ratelimitexceeded", "exhausted your capacity")),
    ("network", ("connection error", "connection reset", "connection refused", "connection aborted",
                 "connection closed", "connection timed out", "network is unreachable", "could not resolve host",
                 "name or service not known", "getaddrinfo", "no such host", "temporary failure in name resolution",
                 "econnreset", "econnrefused", "etimedout", "enotfound", "eai_again", "socket hang up",
                 "fetch failed", "apiconnectionerror", "remote end closed", "broken pipe", "tls handshake timeout")),
)
_STATUS_CODES = {401: "auth", 403: "auth", 429: "rate_limited", 529: "rate_limited"}
# How agents say when a limit resets (T92: from recorded responses): a retry-after header; "try again in 4 days 2 hours",
# "Please retry in 39.8s", "reset after 2h47m"; Claude Code's "usage limit reached|<epoch>"; "resets 3pm" (local).
_RETRY_AFTER = re.compile(r"retry[- ]after[\"':= ]+(\d+(?:\.\d+)?)", re.IGNORECASE)
_UNIT = r"(?:d|days?|h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)(?![a-z])"
_RETRY_IN = re.compile(rf"(?:try again|retry|reset|resets) (?:in|after) ((?:\d+(?:\.\d+)? ?{_UNIT}[ ,]*(?:and )?)+)",
                       re.IGNORECASE)
_PART = re.compile(rf"(\d+(?:\.\d+)?) ?({_UNIT})", re.IGNORECASE)
_EPOCH = re.compile(r"limit reached\|(\d{10})")
_RESETS_AT = re.compile(r"resets(?: at)? (\d{1,2})(?::(\d{2}))? ?(am|pm)(?![a-z])(?: \(([A-Za-z_]+/[A-Za-z_/]+)\))?",
                        re.IGNORECASE)
_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def classify_failure(message: str, status: int | None = None) -> str | None:
    """The ``FAILURE_CODES`` entry an error's text (and HTTP status) points to: ``auth``, ``rate_limited``,
    ``network`` or ``session_not_found``; None when it is none of these (an ordinary failure of the run)."""
    if status in _STATUS_CODES:
        return _STATUS_CODES[int(status)]
    low = (message or "").lower()
    for code, words in _FAILURE_WORDS:
        if any(w in low for w in words):
            return code
    return None


def classify_exception(exc: BaseException) -> str | None:
    """``classify_failure`` for an exception a backend (or its transport) raised: connection errors are ``network``
    whatever they say."""
    code = classify_failure(f"{type(exc).__name__}: {exc}")
    if isinstance(exc, (ConnectionError, TimeoutError)) and code not in ("auth", "rate_limited"):
        return "network"
    return code


def retry_after(message: str, now: float | None = None) -> float | None:
    """When a rate limit resets, as an epoch time, from what the agent said (see the patterns above); None when it
    doesn't say. A clock time without a date ("resets 3pm") is the next such time, in the zone named after it when
    there is one, else on this machine's clock."""
    import datetime as _dt
    text = message or ""
    base = time.time() if now is None else now
    if m := _RETRY_AFTER.search(text):
        return base + float(m.group(1))
    if m := _RETRY_IN.search(text):
        secs = sum(float(n) * _SECONDS[u[0].lower()] for n, u in _PART.findall(m.group(1)))
        if secs > 0:
            return base + secs
    if m := _EPOCH.search(text):
        return float(m.group(1))
    if m := _RESETS_AT.search(text):
        hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
        tz = None
        if m.group(4):   # "resets 3pm (Europe/London)": that zone, when this machine knows it
            try:
                from zoneinfo import ZoneInfo
                tz = ZoneInfo(m.group(4))
            except Exception:  # noqa: BLE001 - no tz database (Windows without tzdata): the local clock
                tz = None
        local = _dt.datetime.fromtimestamp(base, tz) if tz else _dt.datetime.fromtimestamp(base).astimezone()
        at = local.replace(hour=hour, minute=int(m.group(2) or 0), second=0, microsecond=0)
        if at.timestamp() <= base:
            at += _dt.timedelta(days=1)
        return at.timestamp()
    return None


class UnsupportedOperation(BackendError, ValueError):
    """An operation the backend's ``Capabilities`` don't declare (``resume`` on a backend without ``resume``...)."""


def unsupported(backend: str, operation: str, capability: str) -> UnsupportedOperation:
    return UnsupportedOperation(f"agent backend {backend!r} does not support {operation} (capability "
                                f"`{capability}` is off); Workgang should not have asked for it")


# ---- what the engine decides about a run --------------------------------------------------------------
@dataclass(frozen=True)
class Timeouts:
    stall_s: float = 15 * 60         # no event for this long: interrupt, failed{stalled}
    task_s: float = 90 * 60          # whole run: interrupt, failed{timeout}

    @classmethod
    def from_config(cls, config: Any) -> "Timeouts":
        get = getattr(config, "get", lambda _k, _d=None: None)
        return cls(stall_s=float(get("limits.stall_timeout_min") or 15) * 60,
                   task_s=float(get("limits.task_timeout_min") or 90) * 60)


@dataclass
class SessionSpec:
    task_id: str
    cwd: Path
    message: str                         # first prompt (start) or the follow-up (resume)
    role: str = "task"                   # task | reviewer | handoff
    run_id: int = 0
    model: str = ""                      # "" = the backend's default
    effort: str = ""
    budget_usd: float | None = None      # spending cap for this run; None = no cap
    write_scope: list[str] = field(default_factory=list)
    scope_always: list[str] = field(default_factory=list)
    allow: list[str] = field(default_factory=list)     # canonical tool patterns (permissions.py vocabulary)
    timeouts: Timeouts = field(default_factory=Timeouts)
    security: dict[str, Any] = field(default_factory=dict)   # profiles.SecurityProfile.as_dict(), from the engine
    task: Task | None = None             # read-only snapshot, for scripted backends (fake: lines)


# ---- the engine side ----------------------------------------------------------------------------------
@dataclass(frozen=True)
class ToolDecision:
    allowed: bool
    reason: str = ""
    end_turn: bool = False                   # a denial the session must stop for (a permission request)
    request: dict[str, Any] | None = None    # the permission request raised to the user, if any


@runtime_checkable
class Host(Protocol):
    def check_tool(self, tool: str, args: dict[str, Any]) -> ToolDecision:
        """Workgang's decision for one tool call, in canonical tool names. A one-time grant is spent by the call
        that allows it, so a backend asks once per call it is about to run."""
        ...

    async def ask(self, questions: list[dict[str, Any]], context: str, source: str) -> dict[str, Any] | None:
        """Questions for the user: their answer within the live window, else None (the questions are then
        parked in the inbox and the session should end its turn)."""
        ...

    def signal(self, kind: str, payload: dict[str, Any]) -> str:
        """A Workgang verb (``SIGNAL_KINDS``). Returns the text the model sees."""
        ...

    def outcome(self) -> str | None:
        """The turn-ending signal recorded so far this run (``SIGNALS`` minus none), or None."""
        ...

    def parked(self) -> bool:
        """True when the session is waiting on the user (question, review, blocker or permission)."""
        ...

    def reopen(self) -> str:
        """Withdraw a ``complete``/``verdict`` signal because new messages arrived; returns the note that tells
        the model to signal again ("" if nothing was withdrawn)."""
        ...


# ---- the backend side ---------------------------------------------------------------------------------
@runtime_checkable
class Session(Protocol):
    ref: SessionRef

    def events(self) -> AsyncIterator[SessionEvent]: ...
    def send_message(self, text: str) -> Literal["live", "queued"]: ...
    async def interrupt(self, reason: str, grace_s: float = 10, by: str = "user") -> None: ...
    def status(self) -> str: ...        # starting | running | awaiting_host | stopping | ended
    def usage(self) -> Usage: ...
    def pending_messages(self) -> list[str]: ...   # accepted "live" but not delivered: the engine keeps them


@runtime_checkable
class AgentBackend(Protocol):
    name: str

    def capabilities(self) -> Capabilities: ...
    async def start(self, spec: SessionSpec, host: Host) -> Session: ...
    async def resume(self, ref: SessionRef, message: str, spec: SessionSpec, host: Host) -> Session: ...
    async def summarise(self, ref: SessionRef, spec: SessionSpec) -> Summary: ...
    def takeover_argv(self, ref: SessionRef | None, spec: SessionSpec) -> list[str] | None: ...


# ---- the shared Session implementation ----------------------------------------------------------------
Producer = Callable[["StreamSession"], Awaitable[None]]


class StreamSession:
    """A ``Session`` driven by a producer coroutine that emits events through the helpers below.

    The producer runs when ``events()`` is first iterated. If it returns without a terminal event the session
    ends with ``completed`` carrying the host's outcome signal. ``interrupt`` cancels it and ends the stream
    with ``interrupted``. An exception in the producer propagates out of ``events()``: the engine records it
    as a crash."""

    def __init__(self, producer: Producer, *, backend: str, host: Host | None = None, ref: SessionRef = "",
                 resumed: bool = False, live_messages: bool = True, mailbox: Mailbox | None = None):
        self._producer = producer
        self.backend = backend
        self.host = host
        self.ref: SessionRef = ref
        self.resumed = resumed
        self.live_messages = live_messages
        self.mailbox = mailbox if mailbox is not None else Mailbox()
        self._usage = Usage(backend=backend)
        self._usage_sent: dict[str, Any] | None = {k: v for k, v in self._usage.as_dict().items() if k != "wall_s"}
        self._queue: asyncio.Queue[SessionEvent] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._status = "starting"
        self._terminal: SessionEvent | None = None
        self._interrupt: tuple[str, str] | None = None
        self._started_at = time.monotonic()

    # ---- emitting (called by the producer) ----
    def emit(self, event: str, **payload: Any) -> None:
        if self._terminal is not None:
            return                                 # exactly one terminal event, and it is last
        if event in TERMINAL:
            self.flush_usage()
            self._terminal = SessionEvent(event, payload)
            self._status = "ended"
            self._queue.put_nowait(self._terminal)
            return
        if event == STARTED:
            self.ref = str(payload.get("ref") or self.ref or "")
            self._status = "running"
        self._queue.put_nowait(SessionEvent(event, payload))

    def started(self, ref: SessionRef = "", *, model: str = "", **extra: Any) -> None:
        self.emit(STARTED, ref=ref or self.ref, resumed=self.resumed, model=model, backend=self.backend, **extra)

    def progress(self, kind: str, text: str = "", **extra: Any) -> None:
        self.emit(PROGRESS, kind=kind, text=text, **extra)

    def set_ref(self, ref: SessionRef) -> None:
        """A session id learnt after ``started`` (a CLI prints it at exit)."""
        self.ref = ref or self.ref

    def add_usage(self, **fields: Any) -> Usage:
        """Update the cumulative usage: numbers add for ``turns``/token counts/``cost_usd``, others replace."""
        u = self._usage
        for k, v in fields.items():
            if k in ("turns", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
                setattr(u, k, getattr(u, k) + int(v or 0))
            elif k == "cost_usd":
                if v is not None:
                    u.cost_usd = (u.cost_usd or 0.0) + float(v)
            else:
                setattr(u, k, v)
        return u

    def set_usage(self, **fields: Any) -> Usage:
        for k, v in fields.items():
            setattr(self._usage, k, v)
        return self._usage

    def flush_usage(self, **extra: Any) -> None:
        """Emit ``usage`` if it changed since the last one (or ``extra`` is given)."""
        self._usage.wall_s = round(time.monotonic() - self._started_at, 3)
        now = self._usage.as_dict()
        cmp = {k: v for k, v in now.items() if k != "wall_s"}
        if not extra and cmp == self._usage_sent:
            return
        self._usage_sent = cmp
        self._queue.put_nowait(SessionEvent(USAGE, {**now, **extra}))

    def complete(self, summary: str = "", signal: str | None = None) -> None:
        sig = signal or (self.host.outcome() if self.host is not None else None) or "none"
        self.emit(COMPLETED, signal=sig, summary=summary)

    def fail(self, code: str, message: str, retry_at: float | None = None) -> None:
        self.emit(FAILED, code=code, message=message, retry_at=retry_at)

    # ---- Session ----
    async def _run(self) -> None:
        try:
            await self._producer(self)
        except asyncio.CancelledError:
            reason, by = self._interrupt or ("cancelled", "user")
            self.emit(INTERRUPTED, reason=reason, by=by)
            return
        except Exception as e:
            # a dropped connection, an expired sign-in or a usage limit raised by the backend or its transport is the
            # same failure as one reported as an event (T10); anything else propagates out of events() as a crash
            code = classify_exception(e)
            if code in ENVIRONMENT_FAILURES:
                text = f"{type(e).__name__}: {e}"
                self.fail(code, text, retry_at=retry_after(text) if code == "rate_limited" else None)
                return
            self._queue.put_nowait(SessionEvent("__error__", {"exc": e}))
            return
        except BaseException as e:
            self._queue.put_nowait(SessionEvent("__error__", {"exc": e}))
            return
        self.complete()

    async def events(self) -> AsyncIterator[SessionEvent]:
        if self._task is None:
            self._task = asyncio.ensure_future(self._run())
        try:
            while True:
                ev = await self._queue.get()
                if ev.event == "__error__":
                    self._status = "ended"
                    raise ev.payload["exc"]
                yield ev
                if ev.terminal:
                    return
        finally:
            if self._task is not None and not self._task.done():
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)

    def send_message(self, text: str) -> Literal["live", "queued"]:
        if not self.live_messages or self._status == "ended":
            return "queued"
        self.mailbox.put(text)
        return "live"

    def pending_messages(self) -> list[str]:
        return self.mailbox.drain()

    async def interrupt(self, reason: str, grace_s: float = 10, by: str = "user") -> None:
        if self._terminal is not None:
            return
        self._interrupt = (reason, by)
        self._status = "stopping"
        if self._task is None:              # never started: end the stream at once
            self.emit(INTERRUPTED, reason=reason, by=by)
            return
        if not self._task.done():
            self._task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(self._task, return_exceptions=True), timeout=grace_s)
            except asyncio.TimeoutError:
                pass
        if self._terminal is None:
            self.emit(INTERRUPTED, reason=reason, by=by)

    def status(self) -> str:
        return self._status

    def usage(self) -> Usage:
        return self._usage


# ---- supervision: the watchdog both the engine and the Runner.run adapter use --------------------------
async def drive(session: Session, timeouts: Timeouts,
                on_event: Callable[[SessionEvent], None] = lambda _e: None) -> SessionEvent:
    """Consume a session's events, passing each to ``on_event``, and return its terminal event.

    Any event counts as a heartbeat. With no event for ``timeouts.stall_s``, or past ``timeouts.task_s``, the
    session is interrupted (``by = watchdog``) and the result is ``failed{stalled|timeout}``."""
    deadline = time.monotonic() + timeouts.task_s
    it = session.events().__aiter__()
    pending: asyncio.Future[SessionEvent] | None = None
    watchdog: SessionEvent | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(it.__anext__())
            remaining = deadline - time.monotonic()
            done: set[Any] = set()
            if watchdog is None and remaining > 0:
                done, _ = await asyncio.wait({pending}, timeout=min(timeouts.stall_s, remaining))
            elif watchdog is not None:
                done, _ = await asyncio.wait({pending}, timeout=30)
                if not done:          # the backend ignored the interrupt: record it ourselves
                    on_event(SessionEvent(INTERRUPTED, {"reason": watchdog.payload["message"], "by": "watchdog"}))
                    return watchdog
            if not done:
                timed_out = deadline - time.monotonic() <= 0
                code = "timeout" if timed_out else "stalled"
                message = ("task timeout reached" if timed_out
                           else f"no activity for {int(timeouts.stall_s // 60)} min (stalled)")
                watchdog = SessionEvent(FAILED, {"code": code, "message": message, "retry_at": None})
                await session.interrupt(message, by="watchdog")
                continue
            fut, pending = pending, None
            try:
                ev = fut.result()
            except StopAsyncIteration:
                if watchdog is not None:
                    return watchdog
                return SessionEvent(FAILED, {"code": "backend_error", "retry_at": None,
                                             "message": "the session ended without a terminal event"})
            on_event(ev)
            if ev.terminal:
                return watchdog or ev
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        aclose = getattr(it, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except RuntimeError:
                pass
