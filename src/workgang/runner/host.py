"""``BridgeHost``: the ``Host`` the engine passes to a backend, recording what the session signalled in a
``Bridge`` (which the engine reads after the run), and the ``Runner.run`` adapter kept for one release."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from .. import permissions, pricing, profiles
from ..questions import normalise
from .base import AskLive, Bridge, RunContext, RunResult, _never
from .protocol import (FAILED, INTERRUPTED, PERMISSION_REQUIRED, PROGRESS, STARTED, TOOL_REQUESTED,
                       USAGE, AgentBackend, SessionEvent, SessionSpec, Timeouts, ToolDecision, Usage, drive,
                       record)

Check = Callable[[str, dict[str, Any]], "tuple[bool, str]"]


class BridgeHost:
    """A ``Host`` over a ``Bridge``. ``check`` is Workgang's permission decision for a tool call (the engine's
    ``authorize``, with the T31 grants), ``ask`` the live-question window (the engine's ``_ask_live``). With
    ``live = False`` (a backend without the ``live_questions`` capability) questions are parked at once."""

    def __init__(self, bridge: Bridge, *, check: Check, cwd: Path, ask: AskLive = _never, role: str = "task",
                 live: bool = True):
        self.bridge = bridge
        self._check = check
        self._ask = ask if live else _never
        self.cwd = cwd
        self.role = role

    def check_tool(self, tool: str, args: dict[str, Any]) -> ToolDecision:
        ok, reason = self._check(tool, args)
        if ok:
            return ToolDecision(True, reason)
        if self.role == "reviewer":     # read-only: refused quietly, no permission request
            return ToolDecision(False, reason)
        req = permissions.request_payload(tool, args, reason, self.cwd)
        self.bridge.permission = req
        return ToolDecision(False, reason, end_turn=True, request=req)

    async def ask(self, questions: list[dict[str, Any]], context: str, source: str) -> dict[str, Any] | None:
        qs = normalise(questions)
        answer = await self._ask(qs, context, source)
        if answer is None:
            self.bridge.ask_user(qs, context, self.bridge.question_item)
        return answer

    def signal(self, kind: str, payload: dict[str, Any]) -> str:
        b, p = self.bridge, payload
        if kind == "complete":
            return b.complete_task(str(p.get("summary") or ""))
        if kind == "review":
            return b.request_review(str(p.get("path") or ""), str(p.get("summary") or ""))
        if kind == "blocked":
            return b.report_blocked(str(p.get("reason") or ""))
        if kind == "question":
            return b.ask_user(list(p.get("questions") or []), str(p.get("context") or ""), b.question_item)
        if kind == "verdict":
            return b.submit_review(str(p.get("verdict") or ""), str(p.get("comments") or ""))
        if kind == "propose":
            return b.propose_tasks(list(p.get("tasks") or []))
        if kind == "note":
            return b.share_note(str(p.get("kind") or ""), str(p.get("text") or ""))
        raise ValueError(f"unknown signal {kind!r}")

    def outcome(self) -> str | None:
        b = self.bridge
        if b.permission:
            return "permission"
        if b.questions:
            return "question"
        if b.review:
            return "review"
        if b.blocked:
            return "blocked"
        if b.completed is not None:
            return "complete"
        if b.review_verdict is not None:
            return "verdict"
        return None

    def parked(self) -> bool:
        b = self.bridge
        return any(x is not None for x in (b.questions, b.review, b.blocked, b.permission))

    def reopen(self) -> str:
        b, text = self.bridge, ""
        if b.completed is not None:
            b.completed = None
            text += ("\n\n(These arrived as you were finishing. If they change anything, act on them; then call "
                     "complete_task again.)")
        if b.review_verdict is not None:
            b.review_verdict = None
            text += "\n\n(Take this into account, then call submit_review again.)"
        return text


def to_result(terminal: SessionEvent, usage: Usage, ref: str | None) -> RunResult:
    """The terminal event and usage as the legacy ``RunResult`` the engine's outcome logic reads."""
    p = terminal.payload
    record = pricing.resolve(usage)
    res = RunResult(session_id=ref or None, cost_usd=float(record.cost_usd or 0.0), turns=usage.turns,
                    context_tokens=usage.context_tokens, record=record)
    if terminal.event == FAILED:
        res.is_error, res.error = True, str(p.get("message") or "")
        res.code = str(p.get("code") or "")
        if p.get("code") == "rate_limited":
            res.rate_limited_until = float(p.get("retry_at") or 0.0)
            res.is_error = bool(p.get("error", True))
        elif p.get("code") == "budget_exceeded":
            res.budget_exceeded = True
    elif terminal.event == INTERRUPTED:
        res.is_error, res.error = True, str(p.get("reason") or "interrupted")
    return res


# ---- the Runner.run adapter (kept for one release) -------------------------------------------------
def legacy_event(ev: SessionEvent) -> tuple[str, dict[str, Any]] | None:
    """The event in the shape ``RunContext.emit`` received before the protocol (None: nothing was emitted)."""
    p = ev.payload
    if ev.event == STARTED:
        return ("run_command", {"argv": p["argv"]}) if p.get("argv") else None
    if ev.event == PROGRESS:
        if p.get("kind") == "rate_limit_warning":
            return "rate_limit", {"resets_at": p.get("resets_at")}
        return record(ev)
    if ev.event == TOOL_REQUESTED:
        typ, data = record(ev)
        return typ, {k: v for k, v in data.items() if k in ("id", "name", "summary", "input")}
    if ev.event == PERMISSION_REQUIRED:
        return "permission", dict(p)
    if ev.event == USAGE and isinstance(p.get("turn"), dict):
        return "result", dict(p["turn"])
    return None


def spec_from_context(ctx: RunContext) -> SessionSpec:
    return SessionSpec(task_id=ctx.task.id, cwd=ctx.cwd, message=ctx.message, role=ctx.role, model=ctx.model,
                       effort=ctx.effort, budget_usd=ctx.budget_usd, write_scope=list(ctx.write_scope),
                       scope_always=list(ctx.scope_always), allow=[*ctx.allow, *ctx.extra_grants],
                       timeouts=Timeouts.from_config(ctx.config), task=ctx.task,
                       security=profiles.for_task(ctx.config, ctx.task).as_dict())


async def run_legacy(backend: AgentBackend, ctx: RunContext) -> RunResult:
    """``Runner.run`` on top of a backend: start (or resume) a session, drain its events into ``ctx.emit`` in
    the old shapes, and fold the terminal event into a ``RunResult``. ``ctx.mailbox`` is the session's."""
    host = BridgeHost(ctx.bridge, check=ctx.check, cwd=ctx.cwd, ask=ctx.ask_live, role=ctx.role)
    spec = spec_from_context(ctx)
    if ctx.session_id and backend.capabilities().resume:
        session = await backend.resume(ctx.session_id, ctx.message, spec, host)
    else:
        session = await backend.start(spec, host)
    if hasattr(session, "mailbox"):
        session.mailbox = ctx.mailbox     # type: ignore[attr-defined]

    announced: list[str] = []

    def on_event(ev: SessionEvent) -> None:
        if ev.event == STARTED and ev.payload.get("ref"):
            announced.append(str(ev.payload["ref"]))
            ctx.on_session(announced[-1])
        if (old := legacy_event(ev)) is not None:
            ctx.emit(*old)

    terminal = await drive(session, spec.timeouts, on_event)
    if session.ref and session.ref not in announced and session.ref != ctx.session_id:
        ctx.on_session(session.ref)       # learnt after start (a CLI prints its session id at exit)
    return to_result(terminal, session.usage(), session.ref or ctx.session_id)


class LegacyRunner:
    """Mixin: ``run(ctx)`` and ``summarise(ctx)`` of the old ``Runner`` interface, for a backend."""

    def backend_for_context(self, ctx: RunContext) -> AgentBackend:
        return self   # type: ignore[return-value]

    @property
    def supports_resume(self) -> bool:
        return self.capabilities().resume   # type: ignore[attr-defined]

    async def run(self, ctx: RunContext) -> RunResult:
        return await run_legacy(self.backend_for_context(ctx), ctx)

    async def summarise_legacy(self, ctx: RunContext) -> tuple[str, float]:
        s = await self.backend_for_context(ctx).summarise(ctx.session_id or "", spec_from_context(ctx))
        return s.text, float(s.cost_usd or 0.0)

