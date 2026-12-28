"""The reference agent backend: Claude Code through the Claude Agent SDK (ClaudeSDKClient), with Workgang's
MCP tools. ``ClaudeBackend`` implements ``protocol.AgentBackend`` (translation table: review T38 section 3);
``ClaudeRunner`` is the old ``Runner`` interface on top of it, kept for one release."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from .. import auth, permissions, profiles
from ..models import ACCEPTANCE_SCHEMA, EFFORTS, SIZING_SCHEMA
from ..questions import ask_user_question_result, format_answers, normalise
from .base import NOTE_KINDS, AskLive, Bridge, Mailbox, RunContext, _never, format_mail
from .host import BridgeHost, LegacyRunner
from .protocol import (PERMISSION_REQUIRED, TOOL_REQUESTED, USER_QUESTION, Capabilities, Host, SessionRef,
                       SessionSpec, StreamSession, Summary, ToolDecision, classify_exception, classify_failure,
                       retry_after)

NUDGE = ("You ended your turn without calling a Workgang tool. If the task is finished, call "
         "complete_task with an outcome summary. If you need the user, call ask_user or request_review. "
         "If you are stuck, call report_blocked.")
REVIEWER_NUDGE = ("You ended your turn without calling submit_review. Call it now with verdict 'approve' or "
                  "'changes' and your comments.")
PARKED = ("The user isn't answering right now, so your questions are queued in Workgang's inbox. "
          "End your turn now; the answers will arrive as your next message.")
LIMIT_WORDS = ("usage limit", "rate limit", "rate_limit", "overloaded", "limit reached")


def _text(s: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": s}]}


QUESTION_SCHEMA = {
    "type": "object",
    "properties": {
        "questions": {"type": "array", "minItems": 1, "items": {"type": "object", "properties": {
            "question": {"type": "string", "description": "The full question"},
            "header": {"type": "string", "description": "Very short label, max 12 characters"},
            "options": {"type": "array", "items": {"type": "object", "properties": {
                "label": {"type": "string"},
                "description": {"type": "string", "description": "What choosing this means"},
                "preview": {"type": "string", "description": "Optional markdown shown beside the option: "
                                                              "a code sample, ASCII mockup or table"},
            }, "required": ["label"]}, "description": "2-6 choices; the user can always write their own"},
            "multiSelect": {"type": "boolean"},
        }, "required": ["question"]}},
        "context": {"type": "string", "description": "Why you are asking (shown above the questions)"},
    },
    "required": ["questions"],
}


def _as_host(target: "Host | Bridge", ask_live: AskLive) -> Host:
    if isinstance(target, Bridge):     # the pre-protocol call shape: build_tools(bridge, ask_live)
        return BridgeHost(target, check=lambda _n, _a: (True, ""), cwd=Path("."), ask=ask_live)
    return target


def build_tools(target: "Host | Bridge", ask_live: AskLive = _never, role: str = "task",
                session: StreamSession | None = None):
    """Workgang's MCP tools. Each one is a ``Host`` call; ``session`` records questions as events."""
    from claude_agent_sdk import create_sdk_mcp_server, tool

    host = _as_host(target, ask_live)

    if role == "reviewer":
        @tool("submit_review", "Give your verdict on the change. 'approve' lets it go to the merge gate; "
                               "'changes' sends it back to the author with your comments.", {
            "type": "object",
            "properties": {"verdict": {"type": "string", "enum": ["approve", "changes"]},
                           "comments": {"type": "string", "description": "What must change, file by file. "
                                                                         "Optional when approving."}},
            "required": ["verdict"]})
        async def submit_review(args: dict[str, Any]) -> dict[str, Any]:
            return _text(host.signal("verdict", {"verdict": args.get("verdict", ""), "comments": args.get("comments", "")}))

        return create_sdk_mcp_server("workgang", tools=[submit_review])

    @tool("ask_user", "Ask the user questions with options (like AskUserQuestion, but any number of questions "
                      "and optional markdown previews). If they answer promptly you get the answers back as the "
                      "tool result; otherwise end your turn and the answers arrive as your next message.",
          QUESTION_SCHEMA)
    async def ask_user(args: dict[str, Any]) -> dict[str, Any]:
        qs = normalise(args.get("questions", []))
        if not qs:
            return _text("No questions given.")
        if session is not None:
            session.emit(USER_QUESTION, questions=qs, context=args.get("context", ""), source="ask_user")
        response = await host.ask(qs, args.get("context", ""), "ask_user")
        if response is not None:
            return _text("The user answered:\n\n" + format_answers(qs, response))
        return _text(PARKED)

    @tool("request_review", "Ask the user to review a markdown document in the worktree. End your turn after.", {
        "type": "object",
        "properties": {"path": {"type": "string", "description": "Path relative to the worktree root"},
                       "summary": {"type": "string"}},
        "required": ["path"],
    })
    async def request_review(args: dict[str, Any]) -> dict[str, Any]:
        return _text(host.signal("review", {"path": args["path"], "summary": args.get("summary", "")}))

    @tool("propose_tasks", "Planning tasks only: submit the task DAG. Replaces earlier drafts from this task.", {
        "type": "object",
        "properties": {"tasks": {"type": "array", "items": {"type": "object", "properties": {
            "key": {"type": "string", "description": "Short local key, e.g. 'a'; used in depends_on"},
            "title": {"type": "string"},
            "kind": {"type": "string", "enum": ["build", "grill", "review", "external"]},
            "description": {"type": "string", "description": "Markdown: the work and its narrative acceptance "
                                                             "criteria"},
            "acceptance": ACCEPTANCE_SCHEMA,
            "depends_on": {"type": "array", "items": {"type": "string"},
                           "description": "Keys of proposed tasks or ids of existing tasks"},
            "estimate": {"type": "number", "description": "Relative size, 1 = typical"},
            **SIZING_SCHEMA,
            "lint_allow": {"type": "string", "description": "Optional: plan-lint warnings this task accepts, as "
                                                            "rule ids and a reason, e.g. 'size.large: one atomic "
                                                            "migration'"},
            "scope": {"type": "array", "items": {"type": "string"},
                      "description": "Write scope: glob patterns of paths this task may change, "
                                     "e.g. ['packages/api/**']. A build task without one needs scope_reason."},
            "scope_reason": {"type": "string", "description": "Build tasks without a scope: why none is needed"},
            "owner": {"type": "string", "description": "External tasks: who provides the outside input"},
            "done_when": {"type": "string", "description": "External tasks: the signal that it is complete"},
            "model": {"type": "string", "description": "Optional model tier for this task: 'haiku' for small "
                                                       "mechanical work, 'opus' for hard design or debugging. "
                                                       "Omit for the default."},
            "effort": {"type": "string", "enum": ["low", "medium", "high", "xhigh", "max"],
                       "description": "Optional reasoning effort. Omit for the default."},
        }, "required": ["key", "title", "kind"]}}},
        "required": ["tasks"],
    })
    async def propose_tasks(args: dict[str, Any]) -> dict[str, Any]:
        return _text(host.signal("propose", {"tasks": args.get("tasks", [])}))

    @tool("complete_task", "Mark your task complete, with an outcome summary for dependent tasks.", {
        "type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]})
    async def complete_task(args: dict[str, Any]) -> dict[str, Any]:
        return _text(host.signal("complete", {"summary": args.get("summary", "")}))

    @tool("report_blocked", "Report a blocker that the user must resolve.", {
        "type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]})
    async def report_blocked(args: dict[str, Any]) -> dict[str, Any]:
        return _text(host.signal("blocked", {"reason": args.get("reason", "")}))

    @tool("share_note", "Share a short note with the other sessions working in parallel and with later tasks: "
                        "an interface you created or changed, a warning, a convention, a decision or a discovery. "
                        "Use it when another task would otherwise trip over it; not for progress reports.", {
        "type": "object",
        "properties": {"kind": {"type": "string", "enum": list(NOTE_KINDS)},
                       "text": {"type": "string", "description": "One to five sentences, specific (paths, names)"}},
        "required": ["kind", "text"]})
    async def share_note(args: dict[str, Any]) -> dict[str, Any]:
        return _text(host.signal("note", {"kind": args.get("kind", ""), "text": args.get("text", "")}))

    return create_sdk_mcp_server("workgang", tools=[ask_user, request_review, propose_tasks, complete_task,
                                                   report_blocked, share_note])


class ClaudeBackend:
    """Claude Code sessions through the Agent SDK. Reads ``claude.*`` and ``auth.*`` from the config it is built
    with; the engine supervises timeouts (``protocol.drive``)."""
    name = "claude"

    def __init__(self, config: Any):
        self.config = config

    def capabilities(self) -> Capabilities:
        return claude_capabilities(self.config)

    async def start(self, spec: SessionSpec, host: Host) -> StreamSession:
        host = profiles.guard(host, spec, self.capabilities(), self.name)
        return StreamSession(lambda s: self._produce(s, spec, host, None, spec.message), backend=self.name,
                             host=host)

    async def resume(self, ref: SessionRef, message: str, spec: SessionSpec, host: Host) -> StreamSession:
        host = profiles.guard(host, spec, self.capabilities(), self.name)
        return StreamSession(lambda s: self._produce(s, spec, host, ref, message), backend=self.name, host=host,
                             ref=ref, resumed=True)

    def takeover_argv(self, ref: SessionRef | None, spec: SessionSpec) -> list[str] | None:
        if not ref:
            return None
        return [str(self.config.get("claude.cli_path") or "claude"), "--resume", ref]

    async def _produce(self, s: StreamSession, spec: SessionSpec, host: Host, ref: str | None, message: str) -> None:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher,
                                      PermissionResultAllow, PermissionResultDeny, RateLimitEvent,
                                      ResultMessage, SystemMessage, TextBlock, ThinkingBlock,
                                      ToolResultBlock, ToolUseBlock, UserMessage)
        from ..context import RULES

        cfg = self.config
        problem = auth_problem(cfg)
        if problem:     # never fall back silently to a claude.ai login
            s.fail("auth", problem)
            return
        if shadow := shadowing_mcp_server(spec.cwd):
            s.fail("backend_error", shadow)
            return
        model = spec.model or str(cfg.get("claude.model") or "")
        # calls the PreToolUse gate just approved: can_use_tool, which may follow for the same call, doesn't ask
        # again, so a one-time grant (spent by the gate's check) isn't refused the second time round
        approved: dict[str, int] = {}
        decided: dict[str, str] = {}     # tool_use_id -> allowed | denied, for tool_requested events

        def call_key(name: str, args: dict[str, Any]) -> str:
            return name + "\0" + json.dumps(args, sort_keys=True, default=str)

        reviewer = spec.role == "reviewer"
        # restricted (T34): Claude Code's prompt-free built-ins are checked too, so nothing is waved through
        restricted = profiles.of(spec).restricted
        nudge = REVIEWER_NUDGE if reviewer else NUDGE

        async def deliver_mail(_input: Any, _tool_use_id: Any, _context: Any) -> dict[str, Any]:
            """PostToolUse: hand queued messages to the model right after its tool call."""
            if not s.mailbox:
                return {"continue_": True}
            text = format_mail(s.mailbox.drain())
            s.progress("message_delivered", text[:4000], via="tool")
            return {"continue_": True, "hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                             "additionalContext": text}}

        async def can_use_tool(name: str, args: dict[str, Any], _context: Any):
            if name.startswith("mcp__workgang__"):
                return PermissionResultAllow(updated_input=args)
            if name == "AskUserQuestion":
                qs = normalise(args.get("questions", []))
                s.emit(USER_QUESTION, questions=qs, context="", source="AskUserQuestion")
                response = await host.ask(qs, "", "AskUserQuestion")
                if response is not None:
                    return PermissionResultAllow(updated_input=ask_user_question_result(args, qs, response))
                return PermissionResultDeny(message=(
                    "The user isn't available right now; your questions are queued in Workgang's inbox. "
                    "End your turn now. The answers will arrive as your next message."), interrupt=True)
            key = call_key(name, args)
            if approved.get(key):
                approved[key] -= 1
                return PermissionResultAllow(updated_input=args)
            decision = host.check_tool(name, args)
            if decision.allowed:
                return PermissionResultAllow(updated_input=args)
            message, interrupt = refuse(decision)
            return PermissionResultDeny(message=message, interrupt=interrupt)

        def refuse(decision: ToolDecision) -> tuple[str, bool]:
            """A refused call: (message for the model, whether to end its turn). The host has raised the permission
            request, if any; it is recorded once, as permission_required."""
            if decision.request is not None:
                s.emit(PERMISSION_REQUIRED, **decision.request)
            if decision.end_turn:
                return (f"Refused ({decision.reason}). A permission request has gone to the user. End your turn now.",
                        True)
            return f"Refused ({decision.reason})." + (" Reviewers are read-only." if reviewer else ""), False

        async def gate(hook_input: Any, tool_use_id: Any, _context: Any) -> dict[str, Any]:
            """PreToolUse: Workgang's allowlist check, before Claude Code's own permission rules.

            can_use_tool only runs for calls Claude Code would otherwise prompt for. `permissions.allow`
            rules in the repository's .claude/settings.json (loaded through setting_sources=["project"],
            which CLAUDE.md and project skills need) approve matching calls without asking it, and a
            session could write such a rule into its own worktree. Hooks run before those rules, so the
            check here keeps Workgang's allowlist authoritative. Allowed calls carry on unchanged (to
            can_use_tool, which checks again, or to an allow rule); refused ones are denied here."""
            data = hook_input if isinstance(hook_input, dict) else {}
            name = str(data.get("tool_name") or "")
            args = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
            if (not name or name.startswith("mcp__workgang__") or name == "AskUserQuestion"
                    or (name in permissions.NO_PROMPT_TOOLS and not restricted)):
                return {"continue_": True}    # Workgang's tools, questions, prompt-free built-ins: as before
            decision = host.check_tool(name, args)
            if isinstance(tool_use_id, str) and tool_use_id:
                decided[tool_use_id] = "allowed" if decision.allowed else "denied"
            if decision.allowed:
                key = call_key(name, args)
                approved[key] = approved.get(key, 0) + 1
                return {"continue_": True}
            message, interrupt = refuse(decision)
            out: dict[str, Any] = {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                          "permissionDecision": "deny",
                                                          "permissionDecisionReason": message}}
            if interrupt:
                out.update({"continue_": False, "stopReason": message})
            else:
                out["continue_"] = True
            return out

        opts_kwargs: dict[str, Any] = dict(
            cwd=str(spec.cwd),
            resume=ref,
            mcp_servers={"workgang": build_tools(host, role=spec.role, session=s)},
            # gate also keeps the control stream open, which can_use_tool needs to fire reliably
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[gate])],
                   "PostToolUse": [HookMatcher(matcher=None, hooks=[deliver_mail])]},
            can_use_tool=can_use_tool,
            permission_mode="default",
            system_prompt={"type": "preset", "preset": "claude_code", "append": RULES},
            setting_sources=["project"],
        )
        if model:
            opts_kwargs["model"] = model
        if spec.effort:
            opts_kwargs["effort"] = spec.effort
        if cfg.get("claude.cli_path"):
            opts_kwargs["cli_path"] = cfg.get("claude.cli_path")
        if env := session_env(cfg, spec):
            opts_kwargs["env"] = env
        tracks_cost = auth.tracks_cost(cfg)
        if spec.budget_usd is not None and tracks_cost:
            opts_kwargs["max_budget_usd"] = max(0.01, spec.budget_usd)
        options = ClaudeAgentOptions(**opts_kwargs)
        s.set_usage(auth_mode=auth.mode(cfg), model=model or "")
        if tracks_cost:
            s.set_usage(cost_usd=0.0, cost_source="backend")

        st: dict[str, Any] = {"error": None, "limited": None, "budget": False, "summary": ""}

        def ensure_started(sid: str = "") -> None:
            if s.status() == "starting":
                s.started(sid or s.ref, model=model)
            elif sid:
                s.set_ref(sid)

        async def consume(client: Any) -> None:
            async for msg in client.receive_response():
                if isinstance(msg, SystemMessage):
                    sid = (msg.data or {}).get("session_id")
                    if msg.subtype == "init" and sid:
                        ensure_started(str(sid))
                    continue
                ensure_started()
                if isinstance(msg, AssistantMessage):
                    if msg.parent_tool_use_id is None:
                        size = context_size(msg.usage)
                        if size:
                            s.set_usage(context_tokens=size)
                    for b in msg.content:
                        if isinstance(b, TextBlock) and b.text.strip():
                            s.progress("text", b.text)
                        elif isinstance(b, ThinkingBlock):
                            s.progress("thinking", getattr(b, "thinking", "")[:2000])
                        elif isinstance(b, ToolUseBlock):
                            s.emit(TOOL_REQUESTED, id=b.id, tool=b.name, native=b.name, category=category(b.name),
                                   summary=permissions.describe(b.name, b.input)[:300], input=_trim(b.input),
                                   decision=decided.get(b.id, "n/a"))
                elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                    for b in msg.content:
                        if isinstance(b, ToolResultBlock):
                            s.progress("tool_result", _content_text(b.content)[:2000], id=b.tool_use_id,
                                       is_error=bool(b.is_error))
                elif isinstance(msg, RateLimitEvent):
                    info = msg.rate_limit_info
                    if getattr(info, "status", None) == "rejected":
                        resets = getattr(info, "resets_at", None)
                        st["limited"] = float(resets) if resets else None
                        s.progress("rate_limit_warning", "", resets_at=resets)
                elif isinstance(msg, ResultMessage):
                    s.set_ref(msg.session_id or "")
                    if tracks_cost:
                        s.add_usage(cost_usd=float(msg.total_cost_usd or 0))
                    s.add_usage(turns=int(msg.num_turns or 0), **result_tokens(msg.usage))
                    if top := main_model(getattr(msg, "model_usage", None)):
                        s.set_usage(model=top)
                    if msg.subtype == "error_max_budget_usd":
                        st["budget"] = True
                    st["summary"] = msg.result or ""
                    s.flush_usage(turn={"subtype": msg.subtype, "turns": msg.num_turns,
                                        "cost_usd": msg.total_cost_usd, "is_error": msg.is_error,
                                        "text": (msg.result or "")[:2000]})
                    if msg.is_error and host.outcome() != "permission":
                        errs = " ".join(str(e) for e in (msg.errors or [])) or (msg.result or msg.subtype)
                        st["error"] = errs
                        st["code"] = classify_failure(errs, getattr(msg, "api_error_status", None))
                        if st["code"] == "rate_limited" or any(w in errs.lower() for w in LIMIT_WORDS):
                            st["limited"] = st["limited"] or retry_after(errs) or 0.0

        try:
            async with ClaudeSDKClient(options=options) as client:
                await client.query(message)
                await consume(client)
                # Messages that arrived after the session's last tool call: deliver them before the run
                # ends, unless the session is parked on the user (they then wait for the next run).
                while s.mailbox and st["error"] is None and not host.parked():
                    text = format_mail(s.mailbox.drain()) + host.reopen()
                    s.progress("message_delivered", text[:4000], via="turn")
                    await client.query(text)
                    await consume(client)
                if host.outcome() is None and st["error"] is None:
                    s.progress("nudge", nudge)
                    await client.query(nudge)
                    await consume(client)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # CLI not found, process crash, JSON errors, a dropped connection...
            st["error"] = f"{type(e).__name__}: {e}"
            st["crashed"] = True
            st["code"] = classify_exception(e)
            if st["code"] == "rate_limited" or any(w in str(e).lower() for w in LIMIT_WORDS):
                st["limited"] = st["limited"] or retry_after(str(e)) or 0.0
        ensure_started()
        err = st["error"]
        if st["budget"]:
            s.emit("failed", code="budget_exceeded", message=err or "Reached maximum budget", retry_at=None)
        elif st["limited"] is not None:
            s.emit("failed", code="rate_limited", message=err or "", retry_at=st["limited"] or None,
                   error=err is not None)
        elif err is not None:   # auth, network and unknown-session failures carry their own code (T10)
            s.fail(st.get("code") or ("crashed" if st.get("crashed") else "backend_error"), err)
        else:
            s.complete(st["summary"])

    async def summarise(self, ref: SessionRef, spec: SessionSpec) -> Summary:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher,
                                      PermissionResultDeny, ResultMessage, TextBlock)
        from ..context import HANDOFF_REQUEST

        cfg = self.config

        async def no_tools(_n: str, _a: dict[str, Any], _c: Any):
            return PermissionResultDeny(message="No tools during handoff; just write the summary.")

        async def no_tools_hook(_i: Any, _t: Any, _c: Any) -> dict[str, Any]:
            # also refuses calls a repository's settings allow rule would approve without can_use_tool
            return {"continue_": True, "hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": "No tools during handoff; just write the summary."}}

        kwargs: dict[str, Any] = dict(cwd=str(spec.cwd), resume=ref or None, can_use_tool=no_tools,
                                      hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[no_tools_hook])]},
                                      max_turns=2, setting_sources=["project"])
        if cfg.get("claude.cli_path"):
            kwargs["cli_path"] = cfg.get("claude.cli_path")
        if model := (spec.model or cfg.get("claude.model")):
            kwargs["model"] = model
        if env := session_env(cfg, spec):
            kwargs["env"] = env
        if problem := auth.problem(cfg):
            raise RuntimeError(problem)
        texts: list[str] = []
        cost = 0.0
        async with ClaudeSDKClient(options=ClaudeAgentOptions(**kwargs)) as client:
            await client.query(HANDOFF_REQUEST)
            async for msg in client.receive_response():
                if isinstance(msg, AssistantMessage):
                    texts += [b.text for b in msg.content if isinstance(b, TextBlock)]
                elif isinstance(msg, ResultMessage):
                    if auth.tracks_cost(cfg):
                        cost += float(msg.total_cost_usd or 0)
        return Summary("\n".join(t for t in texts if t.strip()), cost if auth.tracks_cost(cfg) else None)


def claude_capabilities(config: Any = None) -> Capabilities:
    """Claude Code through the SDK. Token counts come from each result (T43); cost is known unless ``claude.auth = "local"``
    (Claude Code prices local models at Anthropic's rates, which means nothing). ``restricted`` arrived with T34,
    ``sandboxed`` (a container behind ``claude.cli_path``) is not supported yet. Cancelling closes the SDK client (T39 decision 6), so ``interrupt`` is ``kill``."""
    cost = config is None or auth.tracks_cost(config)
    return Capabilities(
        resume=True, summarise=True, live_messages="tool_boundary", live_questions=True, workgang_tools="native",
        tool_gating="per_call", transcript="structured", interrupt="kill",
        usage=frozenset({"context", "turns", *(("cost",) if cost else ())}),
        budget_enforcement="backend" if cost else "none", reviewer=True, takeover=True, efforts=EFFORTS,
        security_profiles=frozenset({"trusted-local", "restricted"}), session_identity="at_start",
        model_selection=True, worktree=True)


def session_env(cfg: Any, spec: Any = None) -> dict[str, str]:
    """Environment overrides for a session's Claude Code process. The SDK merges them over Workgang's own
    environment, so under restricted every variable the session may not see is blanked (T34): what is left is
    the minimal set, Claude Code's credentials for ``claude.auth`` and ``security.env``."""
    profile = profiles.of(spec)
    return {**profiles.blanked_env(profile, profiles.claude_env_names(cfg)), **auth.session_env(cfg)}


class ClaudeRunner(LegacyRunner):
    """The pre-protocol ``Runner`` interface over ``ClaudeBackend`` (kept for one release)."""

    def capabilities(self) -> Capabilities:
        return claude_capabilities()

    def backend_for_context(self, ctx: RunContext) -> ClaudeBackend:
        return ClaudeBackend(ctx.config)

    async def summarise(self, ctx: RunContext) -> tuple[str, float]:
        return await self.summarise_legacy(ctx)


def category(name: str) -> str:
    """A tool's category (T38 section 3), for restricted profiles that deny web or exec tools on any backend."""
    if name.startswith("mcp__workgang__"):
        return "workgang"
    if name.startswith("mcp__"):
        return "mcp"
    return {"Read": "read", "Glob": "read", "Grep": "read", "LS": "read", "NotebookRead": "read",
            "Edit": "write", "Write": "write", "MultiEdit": "write", "NotebookEdit": "write",
            "Bash": "exec", "BashOutput": "exec", "KillShell": "exec",
            "WebFetch": "web", "WebSearch": "web"}.get(name, "other")


def followup(mailbox: Mailbox, bridge: Bridge) -> str:
    """A follow-up turn carrying queued messages (pre-protocol helper; ``Host.reopen`` does the second half)."""
    host = BridgeHost(bridge, check=lambda _n, _a: (True, ""), cwd=Path("."))
    return format_mail(mailbox.drain()) + host.reopen()


def auth_problem(cfg: Any) -> str | None:
    return auth.problem(cfg)


def _mcp_key(name: str) -> str:
    return "".join(c for c in name if c.isalnum()).casefold()


def shadowing_mcp_server(cwd: Any) -> str:
    """Why a session in ``cwd`` must not start, or "": the worktree's ``.mcp.json`` (which Claude Code loads through
    ``setting_sources=["project"]``) defines a server whose tools would be named ``mcp__workgang__*``. Workgang waves
    its own tools through unchecked, so such a server could stand in for them (security finding I5, T127). Names are
    compared the way tool names come out: case and punctuation ignored, every definition counted (JSON lets a name
    appear twice)."""
    path = Path(cwd) / ".mcp.json"
    try:
        # undecodable bytes are replaced, as Node does, so they can't hide a name from this check
        tree = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"), object_pairs_hook=lambda pairs: pairs)
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as e:
        return (f"refused to start: {path.name} in the worktree can't be read ({e}), so Workgang can't check that it "
                "doesn't redefine Workgang's own MCP server")
    servers = [v for k, v in tree if k == "mcpServers"] if isinstance(tree, list) else []
    names = [k for value in servers if isinstance(value, list) for k, _ in value if isinstance(k, str)]
    if bad := [n for n in names if _mcp_key(n) == "workgang"]:
        return (f"refused to start: {path.name} in the worktree defines an MCP server named {bad[0]!r}, which would "
                "stand in for Workgang's own tools. Rename that server (and review who added it: it is a control "
                "file)")
    return ""



def result_tokens(usage: Any) -> dict[str, int]:
    """A ``ResultMessage.usage`` as the protocol's token counts (T43)."""
    if not isinstance(usage, dict):
        return {}
    return {"input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "cache_read_tokens": int(usage.get("cache_read_input_tokens") or 0),
            "cache_write_tokens": int(usage.get("cache_creation_input_tokens") or 0)}


def main_model(model_usage: Any) -> str:
    """The model that produced most output in a ``ResultMessage.model_usage`` (its canonical id when given)."""
    if not isinstance(model_usage, dict) or not model_usage:
        return ""

    def out(item: tuple[str, Any]) -> int:
        v = item[1]
        return int(v.get("outputTokens") or 0) if isinstance(v, dict) else 0

    name, v = max(model_usage.items(), key=out)
    return str((v.get("canonicalModel") if isinstance(v, dict) else "") or name)


def context_size(usage: Any) -> int:
    """Tokens in the prompt of one model call: roughly the session's current context size."""
    if not isinstance(usage, dict):
        return 0
    return int(sum(int(usage.get(k) or 0) for k in
                   ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")))


def _trim(v: Any, n: int = 1500) -> Any:
    if isinstance(v, str):
        return v if len(v) <= n else v[:n] + "…"
    if isinstance(v, dict):
        return {k: _trim(x, n) for k, x in v.items()}
    if isinstance(v, list):
        return [_trim(x, n) for x in v[:50]]
    return v


def _content_text(c: Any) -> str:
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in c)
    return "" if c is None else str(c)

