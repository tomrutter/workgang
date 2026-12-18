"""Runs a task through the Claude Agent SDK (ClaudeSDKClient) with Workgang's MCP tools."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from .. import auth, permissions
from ..models import ACCEPTANCE_SCHEMA
from ..questions import ask_user_question_result, format_answers, normalise
from .base import NOTE_KINDS, AskLive, Bridge, Mailbox, RunContext, RunResult, _never, format_mail

NUDGE = ("You ended your turn without calling a Workgang tool. If the task is finished, call "
         "complete_task with an outcome summary. If you need the user, call ask_user or request_review. "
         "If you are stuck, call report_blocked.")
REVIEWER_NUDGE = ("You ended your turn without calling submit_review. Call it now with verdict 'approve' or "
                  "'changes' and your comments.")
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


def build_tools(bridge: Bridge, ask_live: AskLive = _never, role: str = "task"):
    from claude_agent_sdk import create_sdk_mcp_server, tool

    if role == "reviewer":
        @tool("submit_review", "Give your verdict on the change. 'approve' lets it go to the merge gate; "
                               "'changes' sends it back to the author with your comments.", {
            "type": "object",
            "properties": {"verdict": {"type": "string", "enum": ["approve", "changes"]},
                           "comments": {"type": "string", "description": "What must change, file by file. "
                                                                         "Optional when approving."}},
            "required": ["verdict"]})
        async def submit_review(args: dict[str, Any]) -> dict[str, Any]:
            return _text(bridge.submit_review(args.get("verdict", ""), args.get("comments", "")))

        return create_sdk_mcp_server("workgang", tools=[submit_review])

    @tool("ask_user", "Ask the user questions with options (like AskUserQuestion, but any number of questions "
                      "and optional markdown previews). If they answer promptly you get the answers back as the "
                      "tool result; otherwise end your turn and the answers arrive as your next message.",
          QUESTION_SCHEMA)
    async def ask_user(args: dict[str, Any]) -> dict[str, Any]:
        qs = normalise(args.get("questions", []))
        if not qs:
            return _text("No questions given.")
        response = await ask_live(qs, args.get("context", ""), "ask_user")
        if response is not None:
            return _text("The user answered:\n\n" + format_answers(qs, response))
        return _text(bridge.ask_user(qs, args.get("context", ""), bridge.question_item))

    @tool("request_review", "Ask the user to review a markdown document in the worktree. End your turn after.", {
        "type": "object",
        "properties": {"path": {"type": "string", "description": "Path relative to the worktree root"},
                       "summary": {"type": "string"}},
        "required": ["path"],
    })
    async def request_review(args: dict[str, Any]) -> dict[str, Any]:
        return _text(bridge.request_review(args["path"], args.get("summary", "")))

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
        return _text(bridge.propose_tasks(args.get("tasks", [])))

    @tool("complete_task", "Mark your task complete, with an outcome summary for dependent tasks.", {
        "type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]})
    async def complete_task(args: dict[str, Any]) -> dict[str, Any]:
        return _text(bridge.complete_task(args.get("summary", "")))

    @tool("report_blocked", "Report a blocker that the user must resolve.", {
        "type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]})
    async def report_blocked(args: dict[str, Any]) -> dict[str, Any]:
        return _text(bridge.report_blocked(args.get("reason", "")))

    @tool("share_note", "Share a short note with the other sessions working in parallel and with later tasks: "
                        "an interface you created or changed, a warning, a convention, a decision or a discovery. "
                        "Use it when another task would otherwise trip over it; not for progress reports.", {
        "type": "object",
        "properties": {"kind": {"type": "string", "enum": list(NOTE_KINDS)},
                       "text": {"type": "string", "description": "One to five sentences, specific (paths, names)"}},
        "required": ["kind", "text"]})
    async def share_note(args: dict[str, Any]) -> dict[str, Any]:
        return _text(bridge.share_note(args.get("kind", ""), args.get("text", "")))

    return create_sdk_mcp_server("workgang", tools=[ask_user, request_review, propose_tasks, complete_task,
                                                   report_blocked, share_note])


class ClaudeRunner:
    supports_resume = True

    async def run(self, ctx: RunContext) -> RunResult:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher,
                                      PermissionResultAllow, PermissionResultDeny, RateLimitEvent,
                                      ResultMessage, SystemMessage, TextBlock, ThinkingBlock,
                                      ToolResultBlock, ToolUseBlock, UserMessage)
        from ..context import RULES

        cfg = ctx.config
        bridge = ctx.bridge
        result = RunResult(session_id=ctx.session_id)
        problem = auth_problem(cfg)
        if problem:     # never fall back silently to a claude.ai login
            result.is_error, result.error = True, problem
            return result
        # calls the PreToolUse gate just approved: can_use_tool, which may follow for the same call, doesn't ask
        # again, so a one-time grant (spent by the gate's check) isn't refused the second time round
        approved: dict[str, int] = {}

        def call_key(name: str, args: dict[str, Any]) -> str:
            return name + "\0" + json.dumps(args, sort_keys=True, default=str)

        reviewer = ctx.role == "reviewer"
        nudge = REVIEWER_NUDGE if reviewer else NUDGE

        async def deliver_mail(_input: Any, _tool_use_id: Any, _context: Any) -> dict[str, Any]:
            """PostToolUse: hand queued messages to the model right after its tool call."""
            if not ctx.mailbox:
                return {"continue_": True}
            text = format_mail(ctx.mailbox.drain())
            ctx.emit("mail_delivered", {"text": text[:4000], "via": "tool"})
            return {"continue_": True, "hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                             "additionalContext": text}}

        async def can_use_tool(name: str, args: dict[str, Any], _context: Any):
            if name.startswith("mcp__workgang__"):
                return PermissionResultAllow(updated_input=args)
            if name == "AskUserQuestion":
                qs = normalise(args.get("questions", []))
                response = await ctx.ask_live(qs, "", "AskUserQuestion")
                if response is not None:
                    return PermissionResultAllow(updated_input=ask_user_question_result(args, qs, response))
                bridge.ask_user(qs, "", bridge.question_item)
                return PermissionResultDeny(message=(
                    "The user isn't available right now; your questions are queued in Workgang's inbox. "
                    "End your turn now. The answers will arrive as your next message."), interrupt=True)
            key = call_key(name, args)
            if approved.get(key):
                approved[key] -= 1
                return PermissionResultAllow(updated_input=args)
            ok, reason = ctx.check(name, args)
            if ok:
                return PermissionResultAllow(updated_input=args)
            message, interrupt = refuse(name, args, reason)
            return PermissionResultDeny(message=message, interrupt=interrupt)

        def refuse(name: str, args: dict[str, Any], reason: str) -> tuple[str, bool]:
            """A refused call: (message for the model, whether to end its turn). Raises the permission request."""
            if reviewer:   # read-only: refuse quietly, no permission request
                return f"Refused ({reason}). Reviewers are read-only.", False
            bridge.permission = permissions.request_payload(name, args, reason, ctx.cwd)
            ctx.emit("permission", bridge.permission)
            return f"Refused ({reason}). A permission request has gone to the user. End your turn now.", True

        async def gate(hook_input: Any, _tool_use_id: Any, _context: Any) -> dict[str, Any]:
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
                    or name in permissions.NO_PROMPT_TOOLS):
                return {"continue_": True}    # Workgang's tools, questions, prompt-free built-ins: as before
            ok, reason = ctx.check(name, args)
            if ok:
                key = call_key(name, args)
                approved[key] = approved.get(key, 0) + 1
                return {"continue_": True}
            message, interrupt = refuse(name, args, reason)
            out: dict[str, Any] = {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                          "permissionDecision": "deny",
                                                          "permissionDecisionReason": message}}
            if interrupt:
                out.update({"continue_": False, "stopReason": message})
            else:
                out["continue_"] = True
            return out

        opts_kwargs: dict[str, Any] = dict(
            cwd=str(ctx.cwd),
            resume=ctx.session_id,
            mcp_servers={"workgang": build_tools(bridge, ctx.ask_live, ctx.role)},
            # gate also keeps the control stream open, which can_use_tool needs to fire reliably
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[gate])],
                   "PostToolUse": [HookMatcher(matcher=None, hooks=[deliver_mail])]},
            can_use_tool=can_use_tool,
            permission_mode="default",
            system_prompt={"type": "preset", "preset": "claude_code", "append": RULES},
            setting_sources=["project"],
        )
        if model := (ctx.model or cfg.get("claude.model")):
            opts_kwargs["model"] = model
        if ctx.effort:
            opts_kwargs["effort"] = ctx.effort
        if cfg.get("claude.cli_path"):
            opts_kwargs["cli_path"] = cfg.get("claude.cli_path")
        if env := auth.session_env(cfg):
            opts_kwargs["env"] = env
        if ctx.budget_usd is not None and auth.tracks_cost(cfg):
            opts_kwargs["max_budget_usd"] = max(0.01, ctx.budget_usd)
        options = ClaudeAgentOptions(**opts_kwargs)

        stall = float(cfg.get("limits.stall_timeout_min") or 15) * 60
        deadline = time.monotonic() + float(cfg.get("limits.task_timeout_min") or 90) * 60

        async def consume(client: Any) -> None:
            it = client.receive_response().__aiter__()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("task timeout reached")
                try:
                    msg = await asyncio.wait_for(it.__anext__(), timeout=min(stall, remaining))
                except StopAsyncIteration:
                    return
                except asyncio.TimeoutError:
                    raise TimeoutError(f"no activity for {int(stall // 60)} min (stalled)")
                if isinstance(msg, SystemMessage):
                    sid = (msg.data or {}).get("session_id")
                    if msg.subtype == "init" and sid:
                        result.session_id = sid
                        ctx.on_session(sid)
                elif isinstance(msg, AssistantMessage):
                    if msg.parent_tool_use_id is None:
                        size = context_size(msg.usage)
                        if size:
                            result.context_tokens = size
                    for b in msg.content:
                        if isinstance(b, TextBlock) and b.text.strip():
                            ctx.emit("assistant", {"text": b.text})
                        elif isinstance(b, ThinkingBlock):
                            ctx.emit("thinking", {"text": getattr(b, "thinking", "")[:2000]})
                        elif isinstance(b, ToolUseBlock):
                            ctx.emit("tool_use", {"id": b.id, "name": b.name,
                                                  "summary": permissions.describe(b.name, b.input)[:300],
                                                  "input": _trim(b.input)})
                elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                    for b in msg.content:
                        if isinstance(b, ToolResultBlock):
                            ctx.emit("tool_result", {"id": b.tool_use_id, "is_error": bool(b.is_error),
                                                     "text": _content_text(b.content)[:2000]})
                elif isinstance(msg, RateLimitEvent):
                    info = msg.rate_limit_info
                    if getattr(info, "status", None) == "rejected":
                        resets = getattr(info, "resets_at", None)
                        result.rate_limited_until = float(resets) if resets else None
                        ctx.emit("rate_limit", {"resets_at": resets})
                elif isinstance(msg, ResultMessage):
                    result.session_id = msg.session_id or result.session_id
                    if auth.tracks_cost(cfg):
                        result.cost_usd += float(msg.total_cost_usd or 0)
                    result.turns += int(msg.num_turns or 0)
                    if msg.subtype == "error_max_budget_usd":
                        result.budget_exceeded = True
                    ctx.emit("result", {"subtype": msg.subtype, "turns": msg.num_turns,
                                        "cost_usd": msg.total_cost_usd, "is_error": msg.is_error,
                                        "text": (msg.result or "")[:2000]})
                    if msg.is_error and not bridge.permission:
                        result.is_error = True
                        errs = " ".join(str(e) for e in (msg.errors or [])) or (msg.result or msg.subtype)
                        result.error = errs
                        if msg.api_error_status == 429 or any(w in errs.lower() for w in LIMIT_WORDS):
                            result.rate_limited_until = result.rate_limited_until or 0.0

        try:
            async with ClaudeSDKClient(options=options) as client:
                await client.query(ctx.message)
                await consume(client)
                # Messages that arrived after the session's last tool call: deliver them before the run
                # ends, unless the session is parked on the user (they then wait for the next run).
                while ctx.mailbox and not result.is_error and not _parked(bridge):
                    text = followup(ctx.mailbox, bridge)
                    ctx.emit("mail_delivered", {"text": text[:4000], "via": "turn"})
                    await client.query(text)
                    await consume(client)
                if not bridge.signalled and not result.is_error:
                    ctx.emit("nudge", {"text": nudge})
                    await client.query(nudge)
                    await consume(client)
        except TimeoutError as e:
            result.is_error, result.error = True, str(e)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # CLI not found, process crash, JSON errors...
            result.is_error, result.error = True, f"{type(e).__name__}: {e}"
            low = str(e).lower()
            if any(w in low for w in LIMIT_WORDS):
                result.rate_limited_until = result.rate_limited_until or 0.0
        return result

    async def summarise(self, ctx: RunContext) -> str:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher,
                                      PermissionResultDeny, ResultMessage, TextBlock)
        from ..context import HANDOFF_REQUEST

        async def no_tools(_n: str, _a: dict[str, Any], _c: Any):
            return PermissionResultDeny(message="No tools during handoff; just write the summary.")

        async def no_tools_hook(_i: Any, _t: Any, _c: Any) -> dict[str, Any]:
            # also refuses calls a repository's settings allow rule would approve without can_use_tool
            return {"continue_": True, "hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": "No tools during handoff; just write the summary."}}

        kwargs: dict[str, Any] = dict(cwd=str(ctx.cwd), resume=ctx.session_id, can_use_tool=no_tools,
                                      hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[no_tools_hook])]},
                                      max_turns=2, setting_sources=["project"])
        if ctx.config.get("claude.cli_path"):
            kwargs["cli_path"] = ctx.config.get("claude.cli_path")
        if model := (ctx.model or ctx.config.get("claude.model")):
            kwargs["model"] = model
        if env := auth.session_env(ctx.config):
            kwargs["env"] = env
        if problem := auth.problem(ctx.config):
            raise RuntimeError(problem)
        texts: list[str] = []
        cost = 0.0
        async with ClaudeSDKClient(options=ClaudeAgentOptions(**kwargs)) as client:
            await client.query(HANDOFF_REQUEST)
            async for msg in client.receive_response():
                if isinstance(msg, AssistantMessage):
                    texts += [b.text for b in msg.content if isinstance(b, TextBlock)]
                elif isinstance(msg, ResultMessage):
                    if auth.tracks_cost(ctx.config):
                        cost += float(msg.total_cost_usd or 0)
        return "\n".join(t for t in texts if t.strip()), cost


def _parked(bridge: Bridge) -> bool:
    return any(x is not None for x in (bridge.questions, bridge.review, bridge.blocked, bridge.permission))


def followup(mailbox: Mailbox, bridge: Bridge) -> str:
    """A follow-up turn carrying queued messages. If the session had already finished, it must
    finish again after taking the messages into account."""
    text = format_mail(mailbox.drain())
    if bridge.completed is not None:
        bridge.completed = None
        text += ("\n\n(These arrived as you were finishing. If they change anything, act on them; then call "
                 "complete_task again.)")
    if bridge.review_verdict is not None:
        bridge.review_verdict = None
        text += "\n\n(Take this into account, then call submit_review again.)"
    return text


def auth_problem(cfg: Any) -> str | None:
    return auth.problem(cfg)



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

