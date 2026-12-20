"""Shared pieces of the runner package: the ``Bridge`` that records what a session signalled (the engine's
``Host`` keeps it), the ``Mailbox``, and the pre-protocol ``Runner`` interface (``RunContext``/``RunResult``),
kept for one release as an adapter over ``protocol.AgentBackend`` (see ``host.run_legacy``)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from ..models import Task
from ..questions import normalise

# ask_live(questions, context, source) -> the user's response dict, or None if they didn't answer in time
AskLive = Callable[[list[dict[str, Any]], str, str], Awaitable["dict[str, Any] | None"]]


async def _never(_q: list[dict[str, Any]], _c: str, _s: str) -> dict[str, Any] | None:
    return None


class Mailbox:
    """Messages for a running session from the user or other sessions, delivered at its next tool call
    (or, if it has stopped calling tools, as a follow-up message before the run ends)."""

    def __init__(self) -> None:
        self.items: list[str] = []

    def put(self, text: str) -> None:
        self.items.append(text)

    def drain(self) -> list[str]:
        out, self.items = self.items, []
        return out

    def __bool__(self) -> bool:
        return bool(self.items)


def format_mail(items: list[str]) -> str:
    return "\n\n".join(items)


NOTE_KINDS = ("interface", "warning", "decision", "convention", "discovery")
REVIEW_VERDICTS = ("approve", "changes")


@dataclass
class Bridge:
    """What a session told Workgang during one run. The engine acts on it after the run ends."""
    questions: list[dict[str, Any]] | None = None
    question_context: str = ""
    review: dict[str, Any] | None = None
    proposed: list[dict[str, Any]] | None = None
    completed: str | None = None
    blocked: str | None = None
    permission: dict[str, Any] | None = None
    review_verdict: dict[str, Any] | None = None    # reviewer sessions: {"verdict", "comments"}
    # supplied by the engine: validates a task proposal, returns an error message or None
    validate_proposal: Callable[[list[dict[str, Any]]], str | None] = lambda tasks: None
    # supplied by the engine: records a shared note, returns the text the session sees
    on_note: Callable[[str, str], str] = lambda kind, text: "Notes are not available here."

    @property
    def signalled(self) -> bool:
        return any(x is not None for x in (self.questions, self.review, self.completed, self.blocked,
                                            self.permission, self.review_verdict))

    # Tool implementations (return the text the session sees) -------------------------------
    question_item: int | None = None   # inbox item already created for parked questions

    def ask_user(self, questions: list[Any], context: str = "", item_id: int | None = None) -> str:
        norm = normalise(questions)
        if not norm:
            return "No questions given."
        self.questions = norm
        self.question_context = context
        self.question_item = item_id
        return ("The user isn't answering right now, so your questions are queued in Workgang's inbox. "
                "End your turn now; the answers will arrive as your next message.")

    def request_review(self, path: str, summary: str = "") -> str:
        self.review = {"path": path, "summary": summary}
        return "Review requested. End your turn now; the verdict and comments will arrive as your next message."

    def propose_tasks(self, tasks: list[dict[str, Any]]) -> str:
        err = self.validate_proposal(tasks or [])
        if err:
            return f"Proposal rejected: {err}. Fix it and call propose_tasks again."
        self.proposed = tasks
        bare = [str(t.get("key")) for t in tasks if str(t.get("kind", "build")) == "build"
                and not any(isinstance(c, dict) and c.get("kind") == "command" for c in t.get("acceptance") or [])]
        warn = (f" Warning: build task(s) {', '.join(bare)} have no command acceptance check; add one under "
                "'acceptance' (propose again) unless there is truly nothing to run." if bare else "")
        return f"{len(tasks)} draft tasks recorded (replacing any earlier proposal).{warn} Now request_review."

    def complete_task(self, summary: str) -> str:
        self.completed = summary or "(no summary)"
        return "Task marked complete. End your turn."

    def report_blocked(self, reason: str) -> str:
        self.blocked = reason
        return "Blocker reported to the user. End your turn."

    def share_note(self, kind: str, text: str) -> str:
        kind = (kind or "discovery").strip().lower()
        if kind not in NOTE_KINDS:
            return f"Unknown kind '{kind}'. Use one of: {', '.join(NOTE_KINDS)}."
        if not (text or "").strip():
            return "Empty note; nothing shared."
        return self.on_note(kind, text.strip())

    def submit_review(self, verdict: str, comments: str = "") -> str:
        verdict = (verdict or "").strip().lower()
        if verdict not in REVIEW_VERDICTS:
            return f"verdict must be one of: {', '.join(REVIEW_VERDICTS)}."
        if verdict == "changes" and not (comments or "").strip():
            return "Say what must change: comments are required with verdict 'changes'."
        self.review_verdict = {"verdict": verdict, "comments": (comments or "").strip()}
        return "Review recorded. End your turn."


@dataclass
class RunContext:
    task: Task
    cwd: Path
    message: str                  # first prompt, or the follow-up message when resuming
    session_id: str | None        # resume this session if set
    allow: list[str]
    bridge: Bridge
    config: Any
    emit: Callable[[str, dict[str, Any]], None]
    on_session: Callable[[str], None]
    extra_grants: list[str] = field(default_factory=list)
    ask_live: AskLive = _never
    write_scope: list[str] = field(default_factory=list)   # effective scope; empty = anywhere
    budget_usd: float | None = None                        # spending cap for this run; None = no cap
    scope_always: list[str] = field(default_factory=list)
    model: str = ""                # "" = the runner's default
    effort: str = ""
    role: str = "task"             # "task" | "reviewer" (read-only; ends with submit_review)
    mailbox: Mailbox = field(default_factory=Mailbox)
    # Workgang's permission decision for a tool call, with the user's grants (T31): (allowed, reason). The
    # engine sets it; a one-time grant is spent by the call that returns True for it, so a runner calls it
    # once per tool call it is about to run. None = the allowlist and extra_grants only.
    authorize: Callable[[str, dict[str, Any]], tuple[bool, str]] | None = None

    def check(self, tool: str, args: dict[str, Any]) -> tuple[bool, str]:
        if self.authorize is not None:
            return self.authorize(tool, args)
        from .. import permissions
        return permissions.check(tool, args, [*self.allow, *self.extra_grants], self.cwd, self.write_scope,
                                 self.scope_always)


@dataclass
class RunResult:
    session_id: str | None = None
    cost_usd: float = 0.0
    is_error: bool = False
    error: str = ""
    rate_limited_until: float | None = None
    context_tokens: int = 0       # context size at the session's last turn
    turns: int = 0
    budget_exceeded: bool = False
    code: str = ""              # the failure code (protocol.FAILURE_CODES) of a failed run, "" otherwise
    record: Any = None          # pricing.CostRecord: the run's usage with its cost provenance (T43)

    @property
    def cost_source(self) -> str:
        return str(getattr(self.record, "cost_source", "") or ("reported" if self.cost_usd else "unavailable"))

    def ledger(self) -> dict[str, Any]:
        """The ``runs`` columns for this result: cost (NULL when unknown), its source, tokens and pricing."""
        if self.record is None:
            return {"cost_usd": self.cost_usd, "cost_source": self.cost_source}
        return self.record.columns()


class Runner(Protocol):
    """Deprecated: implement ``protocol.AgentBackend``. ``host.LegacyRunner`` provides ``run`` for a backend."""
    # False for runners that can't resume a session: the engine then sends a full briefing each run
    supports_resume: bool

    async def run(self, ctx: RunContext) -> RunResult: ...

    async def summarise(self, ctx: RunContext) -> tuple[str, float]:
        """Ask the task's existing session (ctx.session_id) for a handoff summary. No tools.
        Returns (summary, cost in USD)."""
        ...
