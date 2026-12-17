"""A scripted runner for tests and demos. No Claude, no network.

Directives are lines in the task body starting with ``fake:``, executed in order. Checkpoint
directives (ask, review, permission) end the run; the next run (resume) continues after them::

    fake: write src/x.py print("hi")
    fake: ask Which colour?
    fake: review .workgang/reviews/T3.md
    fake: permission rm -rf build
    fake: propose [{"key":"a","title":"A","kind":"build"}]
    fake: fail something broke
    fake: block need credentials
    fake: sleep 0.2
    fake: noop                 # end the turn without signalling (exercises the nudge path)
    fake: note interface POST /users returns {id}     # share_note
    fake: wait_mail 2          # wait up to 2 s for a message from the user / another session
    fake: mail out.txt         # write the messages received so far to out.txt
    fake: reviewer changes Add a test for x   # what a reviewer session says, in order (default approve)

Each run records the model and effort it was given in ``runner.calls``.

Without directives the task writes ``fake/<id>.txt``, commits it and completes.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

from .. import permissions
from ..questions import format_answers, normalise
from .base import RunContext, RunResult

def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)


class FakeRunner:
    supports_resume = True

    def __init__(self) -> None:
        self._cursor: dict[str, int] = {}
        self.calls: list[dict[str, Any]] = []
        self.mail: dict[str, list[str]] = {}

    def _take_mail(self, ctx: RunContext) -> None:
        if ctx.mailbox:
            got = ctx.mailbox.drain()
            self.mail.setdefault(ctx.task.id, []).extend(got)
            ctx.emit("mail_delivered", {"text": "\n\n".join(got), "via": "tool"})

    async def _review(self, ctx: RunContext) -> RunResult:
        t = ctx.task
        res = RunResult(session_id=f"fake-review-{t.id}", cost_usd=0.001)
        lines = [ln.strip()[5:].strip()[8:].strip() for ln in t.body.splitlines()
                 if ln.strip().startswith("fake:") and ln.strip()[5:].strip().startswith("reviewer")]
        key = f"{t.id}:review"
        i = self._cursor.get(key, 0)
        self._cursor[key] = i + 1
        verdict, _, comments = (lines[i] if i < len(lines) else "approve").partition(" ")
        if verdict == "fail":
            res.is_error, res.error = True, comments or "reviewer failed"
            return res
        ctx.bridge.submit_review(verdict, comments)
        return res

    async def run(self, ctx: RunContext) -> RunResult:
        t = ctx.task
        self.calls.append({"task": t.id, "model": ctx.model, "effort": ctx.effort, "role": ctx.role,
                           "message": ctx.message})
        if ctx.role == "reviewer":
            return await self._review(ctx)
        sid = ctx.session_id or f"fake-{t.id}-{t.handoffs}"
        ctx.on_session(sid)
        res = RunResult(session_id=sid, cost_usd=0.001)
        lines = [ln.strip()[5:].strip() for ln in t.body.splitlines() if ln.strip().startswith("fake:")
                 and not ln.strip()[5:].strip().startswith("reviewer")]
        if not lines:
            lines = [f"write fake/{t.id}.txt done by {t.id}", "commit"]
        start = self._cursor.get(t.id, 0)
        first = ctx.message.strip().splitlines()[0][:100] if ctx.message.strip() else ""
        ctx.emit("assistant", {"text": f"Fake runner, step {start + 1}. Got: “{first}”"})
        for i in range(start, len(lines)):
            self._cursor[t.id] = i + 1
            verb, _, rest = lines[i].partition(" ")
            self._take_mail(ctx)
            if verb == "write":
                path, _, content = rest.partition(" ")
                p = ctx.cwd / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content + "\n", encoding="utf-8")
                ctx.emit("tool_use", {"name": "Write", "summary": f"Write({path})"})
            elif verb == "commit":
                _git(ctx.cwd, "add", "-A")
                _git(ctx.cwd, "commit", "-m", rest or f"fake work for {t.id}")
            elif verb in ("ask", "askuq"):
                # "ask" behaves like Workgang's ask_user, "askuq" like Claude Code's AskUserQuestion;
                # rest is a question, or a JSON list of questions
                raw = json.loads(rest) if rest.startswith("[") else [{"question": rest}]
                qs = normalise(raw)
                answer = await ctx.ask_live(qs, "", "AskUserQuestion" if verb == "askuq" else "ask_user")
                if answer is not None:
                    ctx.emit("tool_result", {"text": "The user answered:\n" + format_answers(qs, answer)})
                    continue
                ctx.bridge.ask_user(qs, "", ctx.bridge.question_item)
                return res
            elif verb == "context":
                res.context_tokens = int(rest)
            elif verb == "cost":
                res.cost_usd += float(rest)
                if ctx.budget_usd is not None and res.cost_usd > ctx.budget_usd:
                    res.cost_usd = ctx.budget_usd
                    res.is_error, res.budget_exceeded = True, True
                    res.error = f"Reached maximum budget (${ctx.budget_usd:.2f})"
                    return res
            elif verb == "review":
                p = ctx.cwd / rest
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(f"# Review for {t.id}\n\nPlease approve.\n", encoding="utf-8")
                _git(ctx.cwd, "add", "-A")
                _git(ctx.cwd, "commit", "-m", f"review doc for {t.id}")
                ctx.bridge.request_review(rest, "fake review")
                return res
            elif verb in ("permission", "edit"):
                # permission: a Bash command; edit <path> <content>: an Edit-tool write (scope-checked)
                if verb == "permission":
                    tool, args = "Bash", {"command": rest}
                else:
                    path, _, content = rest.partition(" ")
                    tool, args = "Write", {"file_path": str(ctx.cwd / path), "content": content}
                ok, reason = permissions.check(tool, args, [*ctx.allow, *ctx.extra_grants], ctx.cwd,
                                               ctx.write_scope, ctx.scope_always)
                if not ok:
                    ctx.bridge.permission = permissions.request_payload(tool, args, reason, ctx.cwd)
                    self._cursor[t.id] = i   # retry this step after the grant
                    return res
                if verb == "edit":
                    p = ctx.cwd / path
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(content + "\n", encoding="utf-8")
                ctx.emit("tool_use", {"name": "Bash", "summary": f"Bash({rest})"})
            elif verb == "propose":
                msg = ctx.bridge.propose_tasks(json.loads(rest))
                ctx.emit("tool_result", {"text": msg})
            elif verb == "fail":
                res.is_error, res.error = True, rest or "fake failure"
                return res
            elif verb == "limit":
                res.is_error, res.error, res.rate_limited_until = True, "usage limit reached", 0.0
                self._cursor[t.id] = i + 1
                return res
            elif verb == "block":
                ctx.bridge.report_blocked(rest)
                return res
            elif verb == "sleep":
                await asyncio.sleep(float(rest or 0.1))
            elif verb == "noop":
                return res
            elif verb == "note":
                kind, _, text = rest.partition(" ")
                ctx.emit("tool_result", {"text": ctx.bridge.share_note(kind, text)})
            elif verb == "wait_mail":
                end = asyncio.get_running_loop().time() + float(rest or 2)
                while not ctx.mailbox and asyncio.get_running_loop().time() < end:
                    await asyncio.sleep(0.02)
                self._take_mail(ctx)
            elif verb == "mail":
                p = ctx.cwd / rest
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n---\n".join(self.mail.get(t.id, [])) + "\n", encoding="utf-8")
        _git(ctx.cwd, "add", "-A")
        _git(ctx.cwd, "commit", "-m", f"fake work for {t.id}")
        ctx.bridge.complete_task(f"Fake outcome of {t.id}")
        return res

    async def summarise(self, ctx: RunContext) -> tuple[str, float]:
        self.summaries = getattr(self, "summaries", 0) + 1
        return f"Fake handoff for {ctx.task.id}: earlier work is committed; continue from the next step.", 0.001
