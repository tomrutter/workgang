"""Runs a task through any coding-agent CLI (Codex, Gemini CLI, Copilot CLI, ...) as a subprocess.

An agent profile in ``[agents.<name>]`` with ``type = "cli"`` describes the command. A task picks it
with ``agent: <name>`` in its front matter. The CLI has no Workgang tools, so it reports back with
marker lines at the end of its output (see ``CONTRACT``). Workgang can't vet its tool calls one by
one as it does for Claude: the CLI runs with whatever permissions its own flags give it, and the merge
gate (tests, write scope checked against the real diff, optional reviewer) is what protects main.

The briefing goes in a file in the worktree (``.workgang-briefing.md``, excluded from git) and the
command gets a short instruction pointing at it, so no long or quoted text is passed on a command
line (which is fragile with Windows ``.cmd`` shims).
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..gitops import Git
from .base import RunContext, RunResult

BRIEFING = ".workgang-briefing.md"
MARK = "WORKGANG-RESULT:"
NOTE = "WORKGANG-NOTE:"
REVIEW = "WORKGANG-REVIEW:"

# Starting points; check them against your installed CLI's --help and override any key in the profile.
PRESETS: dict[str, dict[str, Any]] = {
    "codex": {
        "command": ["codex", "exec", "--full-auto", "--skip-git-repo-check", "{prompt}"],
        "resume_command": ["codex", "exec", "resume", "--full-auto", "--skip-git-repo-check", "{session_id}",
                           "{prompt}"],
        "session_pattern": r"session id:\s*([0-9a-fA-F-]{36})",
        "model_args": ["-m", "{model}"],
    },
    "gemini": {
        "command": ["gemini", "--yolo", "-p", "{prompt}"],
        "model_args": ["-m", "{model}"],
    },
    "copilot": {
        "command": ["copilot", "--allow-all-tools", "-p", "{prompt}"],
        "model_args": ["--model", "{model}"],
    },
    "claude": {
        "command": ["claude", "-p", "{prompt}", "--permission-mode", "acceptEdits", "--output-format", "text"],
        "resume_command": ["claude", "-p", "{prompt}", "--resume", "{session_id}", "--permission-mode",
                           "acceptEdits", "--output-format", "text"],
        "model_args": ["--model", "{model}"],
        "effort_args": ["--effort", "{effort}"],
    },
}

CONTRACT = f"""
## How to report back

You are running under Workgang, an orchestrator, without its usual tools. You work in your own git
worktree on your own branch; other agents work in parallel on other tasks. Commit your work with git as
you go (anything left uncommitted is committed for you). Don't push, and don't touch other branches.
Don't commit `{BRIEFING}`.

When you stop, end your final message with exactly one of these, on its own line:

    {MARK} done
    <a short outcome summary for the tasks that build on yours: what changed, where, caveats>

    {MARK} blocked <what the user must fix>
    {MARK} question <what you need the user to decide>
    {MARK} review <path of a markdown document in the worktree for the user to approve>

To tell the other agents about an interface, a warning, a convention, a decision or a discovery, add a
line `{NOTE} <kind> <text>` (kind: interface, warning, convention, decision or discovery).
"""

REVIEW_CONTRACT = f"""
End your final message with `{REVIEW} approve`, or `{REVIEW} changes` followed by what must change.
"""


def profile(raw: dict[str, Any]) -> dict[str, Any]:
    """A profile with its preset filled in under any keys it sets itself."""
    preset = PRESETS.get(str(raw.get("preset") or ""), {})
    return {**preset, **{k: v for k, v in raw.items() if k != "preset"}}


def parse_output(text: str) -> dict[str, Any]:
    """Read the marker lines of an agent's output."""
    out: dict[str, Any] = {"result": None, "arg": "", "summary": "", "notes": [], "review": None}
    lines = text.splitlines()
    for ln in lines:
        s = ln.strip().strip("`*")
        if s.startswith(NOTE):
            kind, _, rest = s[len(NOTE):].strip().partition(" ")
            if rest.strip():
                out["notes"].append((kind.lower(), rest.strip()))
    idx = max((i for i, ln in enumerate(lines) if ln.strip().strip("`*").startswith(MARK)), default=-1)
    if idx >= 0:
        verb, _, arg = lines[idx].strip().strip("`*")[len(MARK):].strip().partition(" ")
        out["result"], out["arg"] = verb.lower(), arg.strip()
        out["summary"] = "\n".join(ln for ln in lines[idx + 1:] if not ln.strip().startswith(NOTE)).strip()
    ridx = max((i for i, ln in enumerate(lines) if ln.strip().strip("`*").startswith(REVIEW)), default=-1)
    if ridx >= 0:
        verb, _, arg = lines[ridx].strip().strip("`*")[len(REVIEW):].strip().partition(" ")
        rest = "\n".join(lines[ridx + 1:]).strip()
        out["review"] = (verb.lower(), "\n".join(x for x in (arg.strip(), rest) if x))
    return out


def _fill(args: list[str], values: dict[str, str]) -> list[str]:
    return [a.format(**values) for a in args]


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    if sys.platform == "win32":   # npm .cmd shims start a child: take the whole tree down
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False)
    else:
        proc.kill()


class CliRunner:
    def __init__(self, raw: dict[str, Any]):
        self.profile = profile(raw)
        if not self.profile.get("command"):
            raise ValueError("a cli agent profile needs `command` (or a known `preset`)")
        self.supports_resume = bool(self.profile.get("resume_command") and self.profile.get("session_pattern"))

    def _argv(self, ctx: RunContext, prompt: str) -> list[str]:
        resume = bool(ctx.session_id and self.supports_resume)
        template = list(self.profile["resume_command"] if resume else self.profile["command"])
        values = {"prompt": prompt, "session_id": ctx.session_id or "", "model": ctx.model, "effort": ctx.effort,
                  "cwd": str(ctx.cwd)}
        argv = _fill(template, values)
        if ctx.model and self.profile.get("model_args"):
            argv += _fill(list(self.profile["model_args"]), values)
        if ctx.effort and self.profile.get("effort_args"):
            argv += _fill(list(self.profile["effort_args"]), values)
        exe = shutil.which(argv[0])   # resolves .cmd / .exe on Windows
        if exe:
            argv[0] = exe
        return argv

    def _write_briefing(self, ctx: RunContext) -> Path:
        path = ctx.cwd / BRIEFING
        text = ctx.message + "\n" + (REVIEW_CONTRACT if ctx.role == "reviewer" else CONTRACT)
        path.write_text(text, encoding="utf-8", newline="\n")
        try:
            g = Git(ctx.cwd)
            common = Path(g.out("rev-parse", "--git-common-dir", cwd=ctx.cwd))
            if not common.is_absolute():
                common = (ctx.cwd / common).resolve()
            excl = common / "info" / "exclude"
            excl.parent.mkdir(parents=True, exist_ok=True)
            have = excl.read_text(encoding="utf-8") if excl.exists() else ""
            if BRIEFING not in have.splitlines():
                with excl.open("a", encoding="utf-8", newline="\n") as f:
                    f.write(("" if not have or have.endswith("\n") else "\n") + BRIEFING + "\n")
        except Exception:
            pass   # not a git checkout (tests); the merge gate would still commit it, which is harmless
        return path

    async def run(self, ctx: RunContext) -> RunResult:
        cfg = ctx.config
        res = RunResult(session_id=ctx.session_id)
        self._write_briefing(ctx)
        mode = str(self.profile.get("prompt_mode") or "file")
        instruction = (f"Read {BRIEFING} in the current directory and do what it says. "
                       "End with the report it asks for.")
        prompt = ctx.message if mode == "arg" else instruction
        argv = self._argv(ctx, prompt)
        env = {**os.environ, **{str(k): str(v) for k, v in (self.profile.get("env") or {}).items()}}
        ctx.emit("run_command", {"argv": [Path(argv[0]).name, *argv[1:]][:40]})
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, cwd=str(ctx.cwd), env=env,
                stdin=asyncio.subprocess.PIPE if mode == "stdin" else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        except (FileNotFoundError, PermissionError, OSError) as e:
            res.is_error, res.error = True, f"could not start {argv[0]}: {e}"
            return res
        if mode == "stdin" and proc.stdin:
            proc.stdin.write((ctx.message + "\n" + CONTRACT).encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
        stall = float(cfg.get("limits.stall_timeout_min") or 15) * 60
        deadline = time.monotonic() + float(cfg.get("limits.task_timeout_min") or 90) * 60
        out: list[str] = []
        chunk: list[str] = []
        assert proc.stdout is not None
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("task timeout reached")
                try:
                    raw = await asyncio.wait_for(proc.stdout.readline(), timeout=min(stall, remaining))
                except asyncio.TimeoutError:
                    raise TimeoutError(f"no output for {int(stall // 60)} min (stalled)")
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                out.append(line)
                chunk.append(line)
                if len(chunk) >= 40:
                    ctx.emit("assistant", {"text": "\n".join(chunk)[-6000:]})
                    chunk = []
            await proc.wait()
        except TimeoutError as e:
            _kill(proc)
            res.is_error, res.error = True, str(e)
        except asyncio.CancelledError:
            _kill(proc)
            raise
        if chunk:
            ctx.emit("assistant", {"text": "\n".join(chunk)[-6000:]})
        text = "\n".join(out)
        if pat := self.profile.get("session_pattern"):
            if m := re.search(str(pat), text):
                res.session_id = m.group(1)
                ctx.on_session(res.session_id)
        ctx.emit("result", {"subtype": "exit", "exit_code": proc.returncode, "text": text[-2000:]})
        if res.is_error:
            return res
        parsed = parse_output(text)
        for kind, note in parsed["notes"]:
            ctx.bridge.share_note(kind, note)
        if ctx.role == "reviewer":
            if parsed["review"]:
                ctx.bridge.submit_review(*parsed["review"])
            elif proc.returncode != 0:
                res.is_error, res.error = True, f"exit code {proc.returncode}: {text[-1500:]}"
            return res
        verb = parsed["result"]
        if verb == "done":
            ctx.bridge.complete_task(parsed["summary"] or parsed["arg"] or text[-1500:])
        elif verb == "blocked":
            ctx.bridge.report_blocked(parsed["arg"] or parsed["summary"] or "(no reason given)")
        elif verb == "question":
            ctx.bridge.ask_user([{"question": parsed["arg"] or parsed["summary"]}], "")
        elif verb == "review":
            ctx.bridge.request_review(parsed["arg"], parsed["summary"])
        elif proc.returncode != 0:
            res.is_error, res.error = True, f"exit code {proc.returncode}: {text[-1500:]}"
        else:
            res.is_error, res.error = True, (f"the agent ended without a `{MARK}` line. Its last output:\n"
                                             f"{text[-1500:]}")
        return res

    async def summarise(self, ctx: RunContext) -> tuple[str, float]:
        return "", 0.0   # no handoff summaries: the engine falls back to the branch's git log
