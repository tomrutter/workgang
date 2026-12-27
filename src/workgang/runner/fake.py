"""A scripted runner for tests and demos. No Claude, no network.

Directives are lines in the task body starting with ``fake:``, executed in order. Checkpoint
directives (ask, review, permission) end the run; the next run (resume) continues after them::

    fake: write src/x.py print("hi")
    fake: ask Which colour?
    fake: review .workgang/reviews/T3.md
    fake: permission rm -rf build
    fake: propose [{"key":"a","title":"A","kind":"build"}]
    fake: fail something broke
    fake: limit 30             # a usage limit that resets in 30 s (failed{rate_limited}, retry_at); bare: unknown reset
    fake: auth token expired   # the sign-in expired (failed{auth})
    fake: network              # the connection dropped (failed{network}); `disconnect` raises ConnectionResetError
    fake: block need credentials
    fake: sleep 0.2
    fake: cost 0.25            # the backend reports $0.25 more for this run
    fake: tokens 1000 200 claude-sonnet-5-5   # token usage (input, output[, cache read, cache write]) and model
    fake: noop                 # end the turn without signalling (exercises the nudge path)
    fake: note interface POST /users returns {id}     # share_note
    fake: wait_mail 2          # wait up to 2 s for a message from the user / another session
    fake: mail out.txt         # write the messages received so far to out.txt
    fake: reviewer changes Add a test for x   # what a reviewer session says, in order (default approve)
    fake: tool WebFetch {"url": "https://example.com"}   # any tool call, checked through the host first
    fake: crash                # the Workgang process dies here, mid-session (faults.SimulatedCrash)
    fake: sh git rebase main   # run a shell command in the worktree (as an agent's Bash would; no permission check)
    fake: complete             # commit and call complete_task now; the next run (e.g. gate feedback) goes on below

``crash`` raises :class:`workgang.faults.SimulatedCrash` out of the session, so nothing in the engine records an end
for the run: the database stays as a killed process leaves it. The cursor has already moved past the line, so the same
``FakeBackend`` instance (pass it to the restarted ``Engine``, like a real agent's transcript surviving on disk) carries
on after it; a new instance starts the script again.

``FakeBackend(strict_sessions=True)`` resumes only sessions it started (or was told about through ``known``): any other
session id ends the run at once with Claude Code's "No conversation found with session ID" failure (code
``session_not_found``), and ``forget(ref)`` makes a session it started unknown again. That is how tests reach the stale-session path.

Each run records the model and effort it was given in ``runner.calls``. ``FakeBackend(capabilities=...)`` (or an
``[agents.<name>]`` profile with ``type = "fake"`` and a ``capabilities`` table) declares less than the full set, and
the fake then behaves like such a backend: no resume or summaries (both refuse), messages queued for the next run,
no cost or context figures, no reviewer role. That is how tests check that the engine degrades as documented. ``FakeBackend`` implements the whole
agent backend protocol (``protocol.AgentBackend``); ``FakeRunner`` is the same class, with the old
``Runner.run`` adapter.

Without directives the task writes ``fake/<id>.txt``, commits it and completes.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from .. import profiles
from ..faults import SimulatedCrash
from ..models import EFFORTS, Task
from ..questions import format_answers, normalise
from .host import LegacyRunner
from .protocol import (PERMISSION_REQUIRED, TOOL_REQUESTED, USER_QUESTION, Capabilities, Host, SessionRef,
                       SessionSpec, StreamSession, Summary, unsupported)


# steps that are safe to run twice; their place is saved only once they are done (see ``_work``)
_REPEATABLE = {"write", "commit", "sh", "sleep", "context", "cost", "tokens", "note", "wait_mail", "mail"}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)


# everything the fake can do; takeover_argv opens a plain shell, so no take-over
FAKE_CAPABILITIES = Capabilities(
    resume=True, summarise=True, live_messages="tool_boundary", live_questions=True, workgang_tools="native",
    tool_gating="per_call", transcript="structured", interrupt="kill", usage=frozenset({"tokens", "cost", "context", "turns"}),
    budget_enforcement="backend", reviewer=True, takeover=False, efforts=EFFORTS,
    security_profiles=frozenset({"trusted-local", "restricted"}), session_identity="at_start", model_selection=True, worktree=True)


class FakeBackend(LegacyRunner):
    name = "fake"

    def __init__(self, capabilities: Capabilities | None = None, name: str = "", strict_sessions: bool = False) -> None:
        self._cursor: dict[str, int] = {}
        self.strict_sessions = strict_sessions
        self.known: set[str] = set()     # session ids this backend started (strict_sessions resumes only these)
        self.calls: list[dict[str, Any]] = []
        self.mail: dict[str, list[str]] = {}
        self.summaries = 0
        self.caps = capabilities or FAKE_CAPABILITIES
        if name:
            self.name = name

    def capabilities(self) -> Capabilities:
        return self.caps

    async def start(self, spec: SessionSpec, host: Host) -> StreamSession:
        if spec.role == "reviewer" and not self.caps.reviewer:
            raise unsupported(self.name, "the reviewer role", "reviewer")
        return self._session(spec, profiles.guard(host, spec, self.caps, self.name), "", spec.message)

    async def resume(self, ref: SessionRef, message: str, spec: SessionSpec, host: Host) -> StreamSession:
        if not self.caps.resume:
            raise unsupported(self.name, "resuming a session", "resume")
        if self.strict_sessions and ref not in self.known:
            t = spec.task or Task(id=spec.task_id, plan_id="", title=spec.task_id)
            self.calls.append({"task": t.id, "model": spec.model, "effort": spec.effort, "role": spec.role,
                               "message": message, "stale": ref})

            async def lost(s: StreamSession) -> None:   # what Claude Code says for a transcript it doesn't have
                s.fail("session_not_found", f"No conversation found with session ID: {ref}")
            return StreamSession(lost, backend=self.name, host=host, ref=ref, resumed=True)
        return self._session(spec, profiles.guard(host, spec, self.caps, self.name), ref, message)

    def forget(self, ref: str) -> None:
        """Make a session this backend started unknown (its transcript was lost)."""
        self.known.discard(ref)

    def _session(self, spec: SessionSpec, host: Host, ref: str, message: str) -> StreamSession:
        t = spec.task or Task(id=spec.task_id, plan_id="", title=spec.task_id)
        self.calls.append({"task": t.id, "model": spec.model, "effort": spec.effort, "role": spec.role,
                           "message": message})
        live = self.caps.live_messages != "none"
        if spec.role == "reviewer":
            return StreamSession(lambda s: self._review(s, t, host), backend=self.name, host=host, live_messages=live)
        sid = ref or f"fake-{t.id}-{t.handoffs}"
        self.known.add(sid)
        return StreamSession(lambda s: self._work(s, spec, t, host, sid, message), backend=self.name, host=host,
                             ref=ref, resumed=bool(ref), live_messages=live)

    def _cost(self, s: StreamSession, usd: float) -> None:
        if self.caps.reports_cost:
            s.add_usage(cost_usd=usd, cost_source="backend")

    async def summarise(self, ref: SessionRef, spec: SessionSpec) -> Summary:
        if not self.caps.summarise:
            raise unsupported(self.name, "handoff summaries", "summarise")
        self.summaries += 1
        return Summary(f"Fake handoff for {spec.task_id}: earlier work is committed; continue from the next step.",
                       0.001)

    def takeover_argv(self, ref: SessionRef | None, spec: SessionSpec) -> list[str] | None:
        return None   # a plain shell in the worktree

    # ---- the scripts ----
    # Where each task's script has got to. Kept in memory and in the worktree's own git directory (never committed,
    # gone with the worktree), so a new Workgang process resumes a script where the last one stopped, as a real
    # session would; the end-to-end demonstrations restart the process between steps (T87).
    @staticmethod
    def _cursor_file(cwd: Any) -> Path | None:
        if not cwd:
            return None
        r = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=str(cwd), capture_output=True, text=True,
                           check=False)
        return Path(r.stdout.strip()) / "workgang-fake-cursor.json" if r.returncode == 0 and r.stdout.strip() else None

    def _saved_cursor(self, cwd: Any, key: str) -> int:
        f = self._cursor_file(cwd)
        try:
            return int(json.loads(f.read_text(encoding="utf-8")).get(key, 0)) if f and f.is_file() else 0
        except (OSError, ValueError):
            return 0

    def _set_cursor(self, cwd: Any, key: str, value: int) -> None:
        self._cursor[key] = value
        f = self._cursor_file(cwd)
        if f is None:
            return
        try:
            data = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else {}
            data[key] = value
            f.write_text(json.dumps(data), encoding="utf-8")
        except (OSError, ValueError):
            pass

    def _take_mail(self, s: StreamSession, t: Task) -> None:
        if s.mailbox:
            got = s.mailbox.drain()
            self.mail.setdefault(t.id, []).extend(got)
            s.progress("message_delivered", "\n\n".join(got), via="tool")

    async def _review(self, s: StreamSession, t: Task, host: Host) -> None:
        s.started(f"fake-review-{t.id}")
        self._cost(s, 0.001)
        lines = [ln.strip()[5:].strip()[8:].strip() for ln in t.body.splitlines()
                 if ln.strip().startswith("fake:") and ln.strip()[5:].strip().startswith("reviewer")]
        key = f"{t.id}:review"
        i = self._cursor.get(key, 0)
        self._cursor[key] = i + 1
        verdict, _, comments = (lines[i] if i < len(lines) else "approve").partition(" ")
        if verdict == "fail":
            s.fail("backend_error", comments or "reviewer failed")
            return
        host.signal("verdict", {"verdict": verdict, "comments": comments})

    async def _work(self, s: StreamSession, spec: SessionSpec, t: Task, host: Host, sid: str, message: str) -> None:
        cwd = spec.cwd
        s.started(sid if self.caps.session_identity == "at_start" else "", model=spec.model)
        if self.caps.session_identity == "at_exit":
            s.set_ref(sid)       # learnt "at exit": not in `started`, but in the run's result
        self._cost(s, 0.001)
        lines = [ln.strip()[5:].strip() for ln in t.body.splitlines() if ln.strip().startswith("fake:")
                 and not ln.strip()[5:].strip().startswith("reviewer")]
        if not lines:
            lines = [f"write fake/{t.id}.txt done by {t.id}", "commit"]
        start = self._cursor.get(t.id, self._saved_cursor(cwd, t.id))
        first = message.strip().splitlines()[0][:100] if message.strip() else ""
        s.progress("text", f"Fake runner, step {start + 1}. Got: \u201c{first}\u201d")
        for i in range(start, len(lines)):
            verb, _, rest = lines[i].partition(" ")
            # A checkpoint step ends the run, and the next run goes on after it, so its place is saved first. Any
            # other step is saved once it is done: a process killed part-way repeats it rather than skipping it.
            if verb not in _REPEATABLE:
                self._set_cursor(cwd, t.id, i + 1)
            elif i > start:
                self._set_cursor(cwd, t.id, i)
            self._take_mail(s, t)
            if verb == "write":
                path, _, content = rest.partition(" ")
                p = cwd / path
                p.parent.mkdir(parents=True, exist_ok=True)
                if p.is_file():
                    p.unlink()    # replace, as an editor would: Windows won't open a hidden file (git's .git) for "w"
                p.write_text(content + "\n", encoding="utf-8")
                s.emit(TOOL_REQUESTED, id="", tool="Write", native="Write", category="write",
                       summary=f"Write({path})", input={}, decision="n/a")
            elif verb == "commit":
                _git(cwd, "add", "-A")
                _git(cwd, "commit", "-m", rest or f"fake work for {t.id}")
            elif verb in ("ask", "askuq"):
                # "ask" behaves like Workgang's ask_user, "askuq" like Claude Code's AskUserQuestion;
                # rest is a question, or a JSON list of questions
                raw = json.loads(rest) if rest.startswith("[") else [{"question": rest}]
                qs = normalise(raw)
                source = "AskUserQuestion" if verb == "askuq" else "ask_user"
                s.emit(USER_QUESTION, questions=qs, context="", source=source)
                answer = await host.ask(qs, "", source)
                if answer is not None:
                    s.progress("tool_result", "The user answered:\n" + format_answers(qs, answer))
                    continue
                return
            elif verb == "context":
                if "context" in self.caps.usage:
                    s.set_usage(context_tokens=int(rest))
            elif verb == "tokens":
                # tokens <input> <output> [<cache read> <cache write>] [<model>]: token usage for the run (T43)
                if "tokens" not in self.caps.usage:
                    continue
                words = rest.split()
                nums = [int(w) for w in words if w.isdigit()]
                names = [w for w in words if not w.isdigit()]
                s.add_usage(**dict(zip(("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"),
                                       nums)))
                if names or not s.usage().model:
                    s.set_usage(model=names[0] if names else spec.model)
            elif verb == "cost":
                if not self.caps.reports_cost:
                    continue
                u = s.add_usage(cost_usd=float(rest))
                if spec.budget_usd is not None and (u.cost_usd or 0) > spec.budget_usd:
                    s.set_usage(cost_usd=spec.budget_usd)
                    s.fail("budget_exceeded", f"Reached maximum budget (${spec.budget_usd:.2f})")
                    return
            elif verb == "review":
                p = cwd / rest
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(f"# Review for {t.id}\n\nPlease approve.\n", encoding="utf-8")
                _git(cwd, "add", "-A")
                _git(cwd, "commit", "-m", f"review doc for {t.id}")
                host.signal("review", {"path": rest, "summary": "fake review"})
                return
            elif verb in ("permission", "edit", "tool"):
                # permission: a Bash command; edit <path> <content>: an Edit-tool write (scope-checked);
                # tool <Name> <json input>: any tool call (nothing runs; the decision is recorded)
                if verb == "permission":
                    tool, args = "Bash", {"command": rest}
                elif verb == "tool":
                    tool, _, raw = rest.partition(" ")
                    args = json.loads(raw) if raw.strip() else {}
                else:
                    path, _, content = rest.partition(" ")
                    tool, args = "Write", {"file_path": str(cwd / path), "content": content}
                if i == start and message.lstrip().startswith("The user denied permission"):
                    # the step this run retries was denied: a real agent finds another way; the fake goes on without it
                    self._set_cursor(cwd, t.id, i + 1)
                    s.progress("text", f"Permission for {tool} denied; carrying on without it.")
                    continue
                decision = host.check_tool(tool, args)
                if not decision.allowed and decision.request is None:
                    # refused outright (a security profile, a reviewer): the session carries on without it
                    s.emit(TOOL_REQUESTED, id="", tool=tool, native=tool, category="other",
                           summary=f"{tool}: refused ({decision.reason})"[:300], input=args, decision="denied")
                    continue
                if not decision.allowed:
                    s.emit(PERMISSION_REQUIRED, **decision.request)
                    self._set_cursor(cwd, t.id, i)   # retry this step after the grant
                    return
                if verb == "edit":
                    p = cwd / path
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(content + "\n", encoding="utf-8")
                if verb == "tool":
                    s.emit(TOOL_REQUESTED, id="", tool=tool, native=tool, category="other",
                           summary=rest[:300], input=args, decision="allowed")
                    continue
                s.emit(TOOL_REQUESTED, id="", tool="Bash", native="Bash", category="exec",
                       summary=f"Bash({rest})", input={}, decision="allowed")
            elif verb == "propose":
                s.progress("tool_result", host.signal("propose", {"tasks": json.loads(rest)}))
            elif verb == "fail":
                s.fail("backend_error", rest or "fake failure")
                return
            elif verb == "limit":
                # limit [seconds]: a usage limit that resets in that many seconds (none given: the backend doesn't say)
                self._set_cursor(cwd, t.id, i + 1)
                s.fail("rate_limited", "usage limit reached" + (f"; retry after {rest} s" if rest else ""),
                       retry_at=time.time() + float(rest) if rest else None)
                return
            elif verb == "auth":
                s.fail("auth", rest or "OAuth token has expired. Please run /login")
                return
            elif verb == "network":
                s.fail("network", rest or "API Error: Connection error (ECONNRESET)")
                return
            elif verb == "disconnect":   # the transport itself dies (an exception out of the session)
                raise ConnectionResetError(rest or "[Errno 104] Connection reset by peer")
            elif verb == "block":
                host.signal("blocked", {"reason": rest})
                return
            elif verb == "sleep":
                await asyncio.sleep(float(rest or 0.1))
            elif verb == "noop":
                return
            elif verb == "crash":
                raise SimulatedCrash("agent.session")
            elif verb == "sh":
                r = subprocess.run(rest, shell=True, cwd=str(cwd), capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", check=False)
                s.emit(TOOL_REQUESTED, id="", tool="Bash", native="Bash", category="exec",
                       summary=f"Bash({rest}) -> {r.returncode}"[:300], input={}, decision="allowed")
            elif verb == "complete":
                _git(cwd, "add", "-A")
                _git(cwd, "commit", "-m", f"fake work for {t.id}")
                host.signal("complete", {"summary": rest or f"Fake outcome of {t.id}"})
                s.complete(rest or f"Fake outcome of {t.id}")
                return
            elif verb == "note":
                kind, _, text = rest.partition(" ")
                s.progress("tool_result", host.signal("note", {"kind": kind, "text": text}))
            elif verb == "wait_mail":
                end = asyncio.get_running_loop().time() + float(rest or 2)
                while not s.mailbox and asyncio.get_running_loop().time() < end:
                    await asyncio.sleep(0.02)
                self._take_mail(s, t)
            elif verb == "mail":
                p = cwd / rest
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n---\n".join(self.mail.get(t.id, [])) + "\n", encoding="utf-8")
        self._set_cursor(cwd, t.id, len(lines))
        _git(cwd, "add", "-A")
        _git(cwd, "commit", "-m", f"fake work for {t.id}")
        host.signal("complete", {"summary": f"Fake outcome of {t.id}"})
        s.complete(f"Fake outcome of {t.id}")


FakeRunner = FakeBackend
