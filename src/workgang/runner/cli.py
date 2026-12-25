"""Runs a task through any coding-agent CLI (Codex, Gemini CLI, Copilot CLI, ...) as a subprocess.

An agent profile in ``[agents.<name>]`` with ``type = "cli"`` describes the command. A task picks it
with ``agent: <name>`` in its front matter. The CLI has no Workgang tools, so it reports back with
marker lines at the end of its output (see ``CONTRACT``). Workgang can't vet its tool calls one by
one as it does for Claude: the CLI runs with whatever permissions its own flags give it, and the merge
gate (tests, write scope checked against the real diff, optional reviewer) is what protects main.

The briefing goes in a file in the worktree (``.workgang-briefing.md``, excluded from git) and the
command gets a short instruction pointing at it, so no long or quoted text is passed on a command
line (which is fragile with Windows ``.cmd`` shims). The session controls the worktree, so the file is
never written through a link planted there (``write_new_file``, security finding H3).

Under the ``restricted`` security profile (T34) a profile must give a ``restricted_command`` (and, to resume,
``restricted_resume_command``) that uses the CLI's own limits, e.g. ``codex exec --sandbox workspace-write``;
without one the agent can't run restricted. The CLI then gets only the minimal environment, the names in
``security.env`` and the profile's ``pass_env``, plus the values in its ``env`` table.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .. import procs, profiles
from ..gitops import Git
from ..models import EFFORTS
from .host import LegacyRunner
from .protocol import (USER_QUESTION, Capabilities, Host, SessionRef, SessionSpec, StreamSession, Summary,
                       classify_failure, retry_after, unsupported)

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
    """Take the CLI and everything it started down (npm shims, node, tool processes): it runs as the leader of its
    own process group (T77). Short grace, as this runs on the event loop while the session is cancelled."""
    if proc.returncode is not None:
        return
    procs.kill_tree(proc.pid, grace_s=1.0)


def cli_capabilities(raw: dict[str, Any]) -> Capabilities:
    """What an agent CLI can do, derived from its profile (preset filled in): resume needs `resume_command` and
    `session_pattern`, model selection `model_args`, effort `effort_args`. A profile may override any field in a
    ``capabilities`` table (to declare less, say), but can't claim live messages, live questions, tool gating,
    summaries or take-over, which the CLI backend can't provide."""
    prof = profile(raw)
    resume = bool(prof.get("resume_command") and prof.get("session_pattern"))
    caps = Capabilities(
        resume=resume, summarise=False, live_messages="none", live_questions=False, workgang_tools="markers",
        tool_gating="none", transcript="lines", interrupt="kill", usage=frozenset(), budget_enforcement="none",
        reviewer=True, takeover=False, efforts=EFFORTS if prof.get("effort_args") else (),
        security_profiles=frozenset({"trusted-local", *(("restricted",) if prof.get("restricted_command") else ())}),
        session_identity="at_exit" if prof.get("session_pattern") else "none",
        model_selection=bool(prof.get("model_args")), worktree=True)
    over = prof.get("capabilities")
    if isinstance(over, dict) and over:
        caps = Capabilities.from_dict(over, caps)
        claimed = [k for k in ("summarise", "live_questions", "takeover") if getattr(caps, k)]
        claimed += [k for k, none in (("live_messages", "none"), ("tool_gating", "none"),
                                      ("workgang_tools", "markers")) if getattr(caps, k) != none]
        if caps.resume and not resume:
            claimed.append("resume")
        if claimed:
            raise ValueError(f"a cli agent profile can't declare {', '.join(claimed)}")
    return caps


class CliBackend(LegacyRunner):
    """An agent CLI as a backend. It can't take live messages (``send_message`` queues them for the next run),
    its tool calls can't be gated, and it reports through marker lines at exit."""
    name = "cli"

    def __init__(self, raw: dict[str, Any], name: str = ""):
        self.profile = profile(raw)
        if not self.profile.get("command"):
            raise ValueError("a cli agent profile needs `command` (or a known `preset`)")
        if name:
            self.name = name
        self._caps = cli_capabilities(self.profile)    # raises on a bad `capabilities` table
        self._resume = self._caps.resume

    def capabilities(self) -> Capabilities:
        return self._caps

    async def start(self, spec: SessionSpec, host: Host) -> StreamSession:
        host = profiles.guard(host, spec, self._caps, self.name)
        return StreamSession(lambda s: self._produce(s, spec, host, None, spec.message), backend=self.name,
                             host=host, live_messages=False)

    async def resume(self, ref: SessionRef, message: str, spec: SessionSpec, host: Host) -> StreamSession:
        if not self._resume:
            raise unsupported(self.name, "resuming a session (the profile needs `resume_command` and "
                                         "`session_pattern`)", "resume")
        host = profiles.guard(host, spec, self._caps, self.name)
        return StreamSession(lambda s: self._produce(s, spec, host, ref, message), backend=self.name, host=host,
                             ref=ref, resumed=True, live_messages=False)

    async def summarise(self, ref: SessionRef, spec: SessionSpec) -> Summary:
        # no handoff summaries: the engine uses the branch's git log without asking (capability `summarise`)
        raise unsupported(self.name, "handoff summaries", "summarise")

    def takeover_argv(self, ref: SessionRef | None, spec: SessionSpec) -> list[str] | None:
        return None

    def _argv(self, ctx: Any, prompt: str, restricted: bool = False) -> list[str]:
        """The command line; ``ctx`` needs ``session_id``, ``model``, ``effort`` and ``cwd``. ``restricted`` uses
        the profile's ``restricted_command``/``restricted_resume_command`` (ValueError when it has none)."""
        resume = bool(ctx.session_id and self._resume)
        key = ("restricted_resume_command" if resume else "restricted_command") if restricted else \
            ("resume_command" if resume else "command")
        if not self.profile.get(key):
            raise ValueError(f"agent '{self.name}' can't run under the restricted security profile: its profile "
                             f"needs `{key}`, a command line that uses the CLI's own limits")
        template = list(self.profile[key])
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

    def _write_briefing(self, cwd: Path, message: str, role: str) -> Path:
        """Write the briefing into the worktree. The session controls the worktree, so the path may hold a symlink
        (or hard link) planted to make Workgang overwrite a host file (security finding H3): a link there is refused
        with ``UnsafePath``, an old regular file is removed, and the new one is created exclusively, which never
        follows a link that appears in between."""
        path = cwd / BRIEFING
        text = message + "\n" + (REVIEW_CONTRACT if role == "reviewer" else CONTRACT)
        write_new_file(path, text)
        try:
            g = Git(cwd)
            common = Path(g.out("rev-parse", "--git-common-dir", cwd=cwd))
            if not common.is_absolute():
                common = cwd / common
            # git discovery reads the worktree's own `.git` file, which the session can rewrite: resolve the folder
            # and refuse links on the two components below it, so the append can't be steered to a host file
            info = common.resolve() / "info"
            excl = info / "exclude"
            if _is_link(info) or _is_link(excl):
                return path
            info.mkdir(exist_ok=True)
            have = excl.read_text(encoding="utf-8") if excl.exists() else ""
            if BRIEFING not in have.splitlines():
                _append_no_follow(excl, ("" if not have or have.endswith("\n") else "\n") + BRIEFING + "\n")
        except Exception:
            pass   # not a git checkout (tests); the merge gate would still commit it, which is harmless
        return path

    async def _produce(self, s: StreamSession, spec: SessionSpec, host: Host, ref: str | None, message: str) -> None:
        cwd = spec.cwd
        try:
            self._write_briefing(cwd, message, spec.role)
        except OSError as e:   # UnsafePath (a planted link), or the file couldn't be written
            s.fail("backend_error", f"could not write the briefing {BRIEFING}: {e}")
            return
        mode = str(self.profile.get("prompt_mode") or "file")
        instruction = (f"Read {BRIEFING} in the current directory and do what it says. "
                       "End with the report it asks for.")
        prompt = message if mode == "arg" else instruction
        security = profiles.of(spec)
        try:
            argv = self._argv(SimpleNamespace(session_id=ref, model=spec.model, effort=spec.effort, cwd=cwd), prompt,
                              restricted=security.restricted)
        except ValueError as e:
            s.fail("backend_error", str(e))
            return
        passed = [str(x) for x in (self.profile.get("pass_env") or [])]
        env = {**profiles.filtered_env(security, passed),
               **{str(k): str(v) for k, v in (self.profile.get("env") or {}).items()}}
        shown = [Path(argv[0]).name, *argv[1:]][:40]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, cwd=str(cwd), env=env,
                stdin=asyncio.subprocess.PIPE if mode == "stdin" else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **procs.group_kwargs())
        except (FileNotFoundError, PermissionError, OSError) as e:
            s.fail("backend_error", f"could not start {argv[0]}: {e}")
            return
        s.started(ref or "", model=spec.model, argv=shown)
        if mode == "stdin" and proc.stdin:
            proc.stdin.write((message + "\n" + CONTRACT).encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
        out: list[str] = []
        chunk: list[str] = []
        assert proc.stdout is not None
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                out.append(line)
                chunk.append(line)
                if len(chunk) >= 40:
                    s.progress("output", "\n".join(chunk)[-6000:])
                    chunk = []
            await proc.wait()
        except asyncio.CancelledError:   # interrupted (the engine's watchdog, take-over, cancel)
            _kill(proc)
            raise
        if chunk:
            s.progress("output", "\n".join(chunk)[-6000:])
        text = "\n".join(out)
        if pat := self.profile.get("session_pattern"):
            if m := re.search(str(pat), text):
                s.set_ref(m.group(1))
        s.flush_usage(turn={"subtype": "exit", "exit_code": proc.returncode, "text": text[-2000:]})
        parsed = parse_output(text)
        for kind, note in parsed["notes"]:
            host.signal("note", {"kind": kind, "text": note})
        if spec.role == "reviewer":
            if parsed["review"]:
                verdict, comments = parsed["review"]
                host.signal("verdict", {"verdict": verdict, "comments": comments})
            elif proc.returncode != 0:
                _fail_exit(s, proc.returncode, text)
            return
        verb = parsed["result"]
        if verb == "done":
            summary = parsed["summary"] or parsed["arg"] or text[-1500:]
            host.signal("complete", {"summary": summary})
            s.complete(summary, "complete")
        elif verb == "blocked":
            host.signal("blocked", {"reason": parsed["arg"] or parsed["summary"] or "(no reason given)"})
        elif verb == "question":
            qs = [{"question": parsed["arg"] or parsed["summary"]}]
            s.emit(USER_QUESTION, questions=qs, context="", source="marker", live=False)
            host.signal("question", {"questions": qs, "context": ""})
        elif verb == "review":
            host.signal("review", {"path": parsed["arg"], "summary": parsed["summary"]})
        elif proc.returncode != 0:
            _fail_exit(s, proc.returncode, text)
        else:
            s.fail("no_signal", f"the agent ended without a `{MARK}` line. Its last output:\n{text[-1500:]}")


class UnsafePath(OSError):
    """A host-side write target in a worktree is a symlink or another reparse point (security finding H3)."""


_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _is_link(path: Path) -> bool:
    """True for a symlink, and on Windows for any reparse point (junctions, mount points). No link is followed."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE)


def _flags(*extra: int) -> int:
    # O_NOFOLLOW is POSIX-only; elsewhere the lstat checks and O_EXCL carry the protection. O_BINARY (Windows) keeps
    # the text's "\n" line endings as they are.
    f = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    for x in extra:
        f |= x
    return f


def write_new_file(path: Path, text: str) -> None:
    """Write ``text`` (UTF-8, "\\n" line endings) to ``path`` inside a worktree the session controls, without ever
    writing through a link: a symlink or reparse point there raises ``UnsafePath`` and is left alone, any other
    existing entry is removed (which also breaks a planted hard link), and the file is created with ``O_EXCL``,
    which fails rather than follows if a link reappears in between."""
    if _is_link(path):
        raise UnsafePath(f"{path} is a symbolic link or reparse point; refusing to write through it")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None:
        if not stat.S_ISREG(st.st_mode):
            raise UnsafePath(f"{path} is not a regular file; refusing to replace it")
        os.unlink(path)
    try:
        fd = os.open(path, _flags(os.O_WRONLY, os.O_CREAT, os.O_EXCL), 0o644)
    except FileExistsError:
        raise UnsafePath(f"{path} reappeared while it was being written; refusing to write through it") from None
    with os.fdopen(fd, "wb") as f:
        f.write(text.encode("utf-8"))


def _append_no_follow(path: Path, text: str) -> None:
    if _is_link(path):
        raise UnsafePath(f"{path} is a symbolic link or reparse point; refusing to append through it")
    fd = os.open(path, _flags(os.O_WRONLY, os.O_APPEND, os.O_CREAT), 0o644)
    with os.fdopen(fd, "ab") as f:
        f.write(text.encode("utf-8"))


def _fail_exit(s: StreamSession, code: int, text: str) -> None:
    """A non-zero exit, classified from the agent's last output (T10): a sign-in, rate-limit, network or unknown-session
    failure gets its own code, anything else is ``backend_error``."""
    tail = text[-1500:]
    kind = classify_failure(tail) or "backend_error"
    s.fail(kind, f"exit code {code}: {tail}", retry_at=retry_after(tail) if kind == "rate_limited" else None)


CliRunner = CliBackend
