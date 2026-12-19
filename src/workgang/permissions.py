"""Allowlist matching for unattended sessions.

A pattern is either a bare tool name (``Edit``) or ``Tool(glob)``. For Bash the glob is matched
against each sub-command of a compound command (split on ``&&``, ``||``, ``;``, ``|``, a lone ``&`` and
newlines), so ``git add . && rm -rf x`` needs both halves allowed. For file tools the glob is matched against
the path relative to the worktree, and any path outside the worktree is always refused.

Permission grants (T31) add to the per-kind allowlist. A grant is the user's answer to a permission request,
recorded in ``state.db`` with its scope (one task, one plan or the whole project, optionally one task kind),
its exact pattern, an optional expiry, who granted it and from which request. A *one-time* grant matches only
the exact action the user saw (the same command in the same working directory, or the same file) and is
spent by its first use. A *persistent* grant matches its pattern more strictly than an allowlist entry does:
a wildcard never stretches over a shell redirection the pattern doesn't spell out.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import scopes

FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "Read"}
WRITE_TOOLS = FILE_TOOLS - {"Read"}
SCOPE_REASON = "outside the task's write scope"
# Claude Code built-ins that read or coordinate and that it runs without a permission prompt. Workgang's
# PreToolUse gate leaves these to Claude Code as before; every other tool (Bash, file writes, web, other
# MCP servers, and any tool not listed here) is checked against the allowlist first, so an allow rule in a
# repository's .claude/settings.json can't approve it behind Workgang's back.
NO_PROMPT_TOOLS = {"Read", "Glob", "Grep", "LS", "NotebookRead", "TodoWrite", "TodoRead", "Task", "Agent",
                   "TaskOutput", "BashOutput", "KillShell", "KillBash", "ToolSearch", "ExitPlanMode",
                   "EnterPlanMode", "ListMcpResourcesTool", "ReadMcpResourceTool", "TaskCreate", "TaskGet",
                   "TaskList", "TaskUpdate", "TaskStop"}
# sub-command separators: && || ; | newlines, and a lone & (not the & of 2>&1, &> or |&)
_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\||\r?\n|\r|(?<![<>&|])&(?![&>]))\s*")
_SUBST = ("$(", "`", "<(", ">(")
_PAT = re.compile(r"^(?P<tool>[\w*]+)(?:\((?P<arg>.*)\))?$")


def _norm(p: str) -> str:
    return p.replace("\\", "/")


def describe(tool: str, args: dict[str, Any]) -> str:
    if tool == "Bash":
        return f"Bash({args.get('command', '')})"
    for key in ("file_path", "notebook_path", "path", "pattern", "url"):
        if key in args:
            return f"{tool}({args[key]})"
    return tool


def _file_arg(args: dict[str, Any]) -> str | None:
    for key in ("file_path", "notebook_path", "path"):
        if key in args and isinstance(args[key], str):
            return args[key]
    return None


def inside(path: str, root: Path) -> bool:
    """Is ``path`` inside ``root``, after symlinks, Unicode form and (where the filesystem ignores it) case?"""
    return scopes.under(str(path), str(root)) is not None




def split_command(cmd: str) -> list[str]:
    """The sub-commands of a shell command line, each checked on its own."""
    return [p for p in _SPLIT.split(cmd.strip()) if p]


def _rel_target(target: str, root: Path | None) -> str | None:
    """``target`` relative to ``root`` (when given), normalised; None when it climbs out of ``root``."""
    p = Path(target)
    if root is not None and p.is_absolute():   # resolved on both sides: /var/... and /private/var/... are one place
        return scopes.under(target, str(root))
    rel = scopes.nfc(_norm(os.path.normpath(target))) if target else target
    if root is not None and (rel == ".." or rel.startswith("../")):
        return None
    return rel


# harmless redirections a strict (grant) match ignores: fd duplication and discarding output
_HARMLESS_REDIRECT = re.compile(r"\d*>&\d+|\d*>\s*/dev/null|\d*>\s*NUL\b")


def _part_matches(part: str, parg: str, strict: bool) -> bool:
    if not fnmatch.fnmatchcase(part, parg):
        return False
    if strict:
        bare = _HARMLESS_REDIRECT.sub("", part)
        if any(c in bare and c not in parg for c in "<>"):
            return False    # a wildcard never stretches over a redirection the pattern doesn't name
    return True


def matches(pattern: str, tool: str, args: dict[str, Any], root: Path | None = None, strict: bool = False) -> bool:
    """Does ``pattern`` cover this call? ``strict`` (used for grants) also refuses Bash sub-commands whose
    redirections the pattern doesn't spell out."""
    m = _PAT.match(pattern.strip())
    if not m:
        return False
    ptool, parg = m.group("tool"), m.group("arg")
    if not fnmatch.fnmatchcase(tool, ptool):
        return False
    if parg is None:
        return True
    if tool == "Bash":
        parts = split_command(str(args.get("command", "")))
        return bool(parts) and all(_part_matches(p, parg, strict) for p in parts)
    target = _file_arg(args)
    if target is None:
        if tool in FILE_TOOLS or not isinstance(args.get("url"), str):
            return False
        return fnmatch.fnmatchcase(args["url"], parg)   # WebFetch(https://host/*)
    rel = _rel_target(target, root)
    if rel is None:
        return False
    ci = scopes.case_insensitive(root) if root is not None else False
    return fnmatch.fnmatchcase(scopes.fold(rel, ci), scopes.fold(_norm(parg), ci))


def _hard_refusal(tool: str, args: dict[str, Any], root: Path | None, scope: list[str] | None,
                  always: list[str] | None) -> str:
    """Refusals no allowlist entry or grant can lift: file writes outside the worktree or the write scope."""
    if root is not None and tool in WRITE_TOOLS:
        target = _file_arg(args)
        if target is not None and not inside(target, root):
            return f"{tool} outside the task worktree: {target}"
        if target is not None and scope:
            ci = scopes.case_insensitive(root)
            rel = scopes.relative(target, str(root), ci)
            if rel is not None and not scopes.in_scope(rel, scope, always, ci):
                return f"{SCOPE_REASON}: {rel}"
    return ""


def check(tool: str, args: dict[str, Any], allow: list[str], root: Path | None,
          scope: list[str] | None = None, always: list[str] | None = None) -> tuple[bool, str]:
    """Return (allowed, reason). File writes must stay inside the worktree and the task's write scope."""
    ok, reason, _ = check_with_grants(tool, args, allow, root, scope, always)
    return ok, reason


def check_with_grants(tool: str, args: dict[str, Any], allow: list[str], root: Path | None,
                      scope: list[str] | None = None, always: list[str] | None = None,
                      grants: list["Grant"] | tuple["Grant", ...] = (),
                      now: float | None = None) -> tuple[bool, str, list["Grant"]]:
    """:func:`check` with the user's grants: (allowed, reason, the grants the decision relied on). A one-time
    grant in the list is not spent here; the caller spends it (``Store.use_grant``) before the call runs."""
    hard = _hard_refusal(tool, args, root, scope, always)
    if hard:
        return False, hard, []
    now = time.time() if now is None else now
    live = [g for g in grants if g.active(now)]
    for g in live:
        if g.once and exact_matches(g, tool, args, root):
            return True, f"one-time grant #{g.id}", [g]
    persistent = [g for g in live if not g.once]
    if tool == "Bash":
        cmd = str(args.get("command", ""))
        if not cmd.strip():
            return False, "empty command", []
        if any(x in cmd for x in _SUBST):
            return False, f"command substitution needs approval: {cmd}", []
        used: list[str] = []
        relied: list[Grant] = []
        for part in split_command(cmd):
            pat = next((p for p in allow if matches(p, "Bash", {"command": part}, root)), None)
            if pat is None:
                g = next((g for g in persistent if matches(g.pattern, "Bash", {"command": part}, root, strict=True)), None)
                if g is None:
                    return False, f"not in allowlist: Bash({part})", []
                pat = f"grant #{g.id}"
                if g not in relied:
                    relied.append(g)
            used.append(pat)
        return True, ", ".join(sorted(set(used))), relied
    for pat in allow:
        if matches(pat, tool, args, root):
            return True, pat, []
    for g in persistent:
        if matches(g.pattern, tool, args, root, strict=True):
            return True, f"grant #{g.id}", [g]
    return False, f"not in allowlist: {describe(tool, args)}", []


def canonical_action(tool: str, args: dict[str, Any], root: Path | None) -> str:
    """The exact action a one-time grant is bound to: the whole command line for Bash, the resolved path for
    file tools, else the call's description plus a digest of its input when the description is just the tool."""
    if tool == "Bash":
        return f"Bash({args.get('command', '')})"
    target = _file_arg(args)
    if target is not None:
        p = Path(target)
        if not p.is_absolute() and root is not None:
            p = Path(root) / p
        # one spelling per file: NFC, and case-folded where the filesystem ignores case (so a one-time grant covers
        # the same file however it is spelt, and only that file)
        ci = scopes.case_insensitive(root) if root is not None else False
        return f"{tool}({scopes.fold(_norm(os.path.realpath(p)), ci)})"
    d = describe(tool, args)
    if d == tool:
        digest = hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:16]
        return f"{tool}#{digest}"
    return d


def _same_dir(a: str | Path, b: str | Path) -> bool:
    ci = scopes.case_insensitive(b)
    return scopes.fold(os.path.normcase(os.path.realpath(a)), ci) == scopes.fold(os.path.normcase(os.path.realpath(b)), ci)


def exact_matches(g: "Grant", tool: str, args: dict[str, Any], root: Path | None) -> bool:
    """A one-time grant covers only the very action the user approved, in the same working directory."""
    if g.tool != tool or not g.action:
        return False
    if g.cwd and (root is None or not _same_dir(g.cwd, root)):
        return False
    return canonical_action(tool, args, root) == g.action


def request_payload(tool: str, args: dict[str, Any], reason: str, root: Path | None) -> dict[str, Any]:
    """What goes into the inbox when a call is refused: the exact command or path, the working directory,
    and the canonical action a one-time grant would be bound to."""
    payload: dict[str, Any] = {"tool": tool, "input": args, "reason": reason, "describe": describe(tool, args),
                               "suggest": suggest_pattern(tool, args, root),
                               "action": canonical_action(tool, args, root),
                               "cwd": str(root) if root is not None else ""}
    if tool == "Bash":
        payload["command"] = str(args.get("command", ""))
    if reason.startswith(SCOPE_REASON):
        rel = reason.split(": ", 1)[1]
        payload.update({"scope": True, "path": rel, "suggest_scope": scopes.suggest(rel)})
    return payload


def suggest_pattern(tool: str, args: dict[str, Any], root: Path | None = None) -> str:
    """A reasonable persistent-grant pattern for a refused call: the command's first one or two words, the
    file itself, or the URL's site. The user can edit it before granting."""
    if tool == "Bash":
        first = (split_command(str(args.get("command", ""))) or [""])[0]
        words = first.split()
        stem = " ".join(words[:2]) if len(words) > 1 and not words[1].startswith("-") else (words[0] if words else "")
        return f"Bash({stem}*)"
    target = _file_arg(args)
    if target is not None:
        rel = _rel_target(target, root) if root is not None else _norm(target)
        if rel:
            return f"{tool}({rel})"
    url = args.get("url")
    if isinstance(url, str):
        m = re.match(r"^(https?://[^/?#]+)", url)
        if m:
            return f"{tool}({m.group(1)}/*)"
    return tool


# ==== grants (T31) ==============================================================================
GRANT_SCOPES = ("task", "plan", "project")
_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw]?)\s*$", re.I)
_UNIT = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


@dataclass
class Grant:
    id: int = 0
    scope: str = "task"          # task | plan | project
    scope_ref: str = ""          # the task or plan id; "" for project
    kind: str = ""               # only tasks of this kind ("" = any kind)
    tool: str = ""
    pattern: str = ""            # persistent: the Tool(glob) pattern; one-time: the description shown
    action: str = ""             # one-time: the canonical action it is bound to (canonical_action)
    cwd: str = ""                # one-time: the working directory it is bound to
    once: bool = False
    expires_at: float | None = None
    created_at: float = 0.0
    granted_by: str = ""         # the person's name
    actor: str = "user"
    task_id: str = ""            # the requesting task, session and inbox item
    session_id: str = ""
    inbox_id: int = 0
    note: str = ""
    used_at: float | None = None
    uses: int = 0
    revoked_at: float | None = None
    revoked_by: str = ""

    def state(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if self.revoked_at is not None:
            return "revoked"
        if self.once and self.used_at is not None:
            return "used"
        if self.expires_at is not None and now >= self.expires_at:
            return "expired"
        return "active"

    def active(self, now: float | None = None) -> bool:
        return self.state(now) == "active"

    def applies_to(self, task_id: str, plan_id: str, kind: str) -> bool:
        if self.kind and self.kind != kind:
            return False
        if self.scope == "project":
            return True
        if self.scope == "plan":
            return self.scope_ref == plan_id
        return self.scope == "task" and self.scope_ref == task_id

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        return {**asdict(self), "state": self.state(now)}


def validate_pattern(pattern: str) -> str:
    """A persistent grant's pattern, stripped, or ValueError when it is too broad to grant: a wildcard tool
    name, all of Bash, or every file a write tool could touch."""
    pattern = str(pattern or "").strip()
    m = _PAT.match(pattern)
    if not m:
        raise ValueError(f"not a permission pattern: {pattern!r} (use Tool or Tool(glob))")
    ptool, parg = m.group("tool"), m.group("arg")
    if any(c in ptool for c in "*?["):
        raise ValueError("a grant names one tool, without wildcards")
    if ptool == "Bash" or ptool in WRITE_TOOLS:
        if parg is None or not parg.replace("*", "").replace("?", "").strip(" /."):
            raise ValueError(f"{pattern!r} is too broad: name the command or file, e.g. "
                             f"{'Bash(make test*)' if ptool == 'Bash' else ptool + '(docs/*.md)'}")
    return pattern


def parse_duration(value: Any) -> float:
    """Seconds in ``value``: a number of seconds or "90s", "15m", "1h", "24h", "7d", "2w"."""
    if isinstance(value, bool):
        raise ValueError(f"not a duration: {value!r}")
    if isinstance(value, (int, float)):
        secs = float(value)
    else:
        m = _DURATION.match(str(value))
        if not m:
            raise ValueError(f"not a duration: {value!r} (e.g. 15m, 1h, 7d)")
        secs = float(m.group(1)) * _UNIT[m.group(2).lower()]
    if secs <= 0:
        raise ValueError("an expiry must be in the future")
    return secs


def expiry_from(response: dict[str, Any], now: float | None = None) -> float | None:
    """The expiry a response asks for: ``expires_at`` (a Unix time) or ``expires_in`` (a duration); None = never."""
    now = time.time() if now is None else now
    at = response.get("expires_at")
    if at not in (None, "", 0):
        at = float(at)
        if at <= now:
            raise ValueError("an expiry must be in the future")
        return at
    within = response.get("expires_in")
    if within in (None, "", 0, "never"):
        return None
    return now + parse_duration(within)


# ==== command analysis for security profiles (T34) ===============================================
# Heuristics over a command line, used by ``profiles`` for refusals no grant can lift. They read what a
# command says, not what it does: a program the command runs (a test suite, a script) can still do anything
# the user can. Only an OS sandbox enforces that (the ``sandboxed`` profile, T36).
WRITE_COMMANDS = {"mkdir", "rm", "rmdir", "mv", "cp", "touch", "tee", "ln", "chmod", "chown", "truncate", "install",
                  "rsync", "unlink", "shred", "del", "erase", "copy", "move", "xcopy", "robocopy", "md", "rd", "ren",
                  "new-item", "remove-item", "set-content", "add-content", "out-file", "copy-item", "move-item",
                  "rename-item", "ni", "ri"}
CD_COMMANDS = {"cd", "pushd", "chdir", "set-location", "sl"}
NETWORK_COMMANDS = {"curl", "wget", "nc", "ncat", "netcat", "telnet", "ssh", "scp", "sftp", "ftp", "aria2c",
                    "http", "https", "xh", "invoke-webrequest", "iwr", "invoke-restmethod", "irm",
                    "start-bitstransfer"}
GIT_NETWORK = {"clone", "fetch", "pull", "push", "ls-remote", "submodule"}
GIT_READ = {"status", "diff", "log", "show", "ls-files", "rev-parse", "blame", "grep", "branch", "describe",
            "cat-file", "ls-tree", "shortlog"}
_REDIRECT_TARGET = re.compile(r"(?:\d*|&)>>?\|?\s*(\"[^\"]*\"|'[^']*'|[^\s;&|<>()]+)")
_DISCARD = {"/dev/null", "nul", "/dev/stdout", "/dev/stderr", "$null"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_LAUNCHERS = {"uv", "uvx", "pipx", "npx", "poetry", "pdm", "hatch", "rye", "py", "python", "python3", "env"}


def words(part: str) -> list[str]:
    """A sub-command's words, quotes removed (best effort; Windows paths keep their backslashes)."""
    import shlex
    text = part.strip().lstrip("(").rstrip(")").strip()
    try:
        out = shlex.split(text, posix="\\" not in text)
    except ValueError:
        out = text.split()
    return [w[1:-1] if len(w) > 1 and w[0] == w[-1] and w[0] in "\"'" else w for w in out]


def command_name(ws: list[str]) -> tuple[str, list[str]]:
    """(the program a sub-command runs, lower case without directory or .exe, its arguments); leading
    ``VAR=value`` assignments are skipped."""
    i = 0
    while i < len(ws) and _ASSIGN.match(ws[i]):
        i += 1
    if i >= len(ws):
        return "", []
    name = _norm(ws[i]).rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if name.endswith(ext):
            name = name[:-len(ext)]
    return name, ws[i + 1:]


def _git_sub(args: list[str]) -> tuple[str, str | None]:
    """(git subcommand, the ``-C`` directory if any)."""
    cdir, i = None, 0
    while i < len(args):
        a = args[i]
        if a == "-C" and i + 1 < len(args):
            cdir, i = args[i + 1], i + 2
            continue
        if a in ("-c", "--git-dir", "--work-tree") and i + 1 < len(args):
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return a.lower(), cdir
    return "", cdir


def _outside(target: str, root: Path) -> bool:
    """Is ``target`` (absolute, ``~``-relative or relative to the worktree) outside ``root``? Targets with
    variables can't be resolved and count as inside (the heuristic's known gap)."""
    t = target.strip()
    if not t or t.lower() in _DISCARD or any(c in t for c in "$%*?"):
        return False
    if t.startswith("~"):
        t = os.path.expanduser(t)
    return not inside(t, root)


def outside_writes(cmd: str, root: Path) -> list[str]:
    """What a command line visibly writes, or moves into, outside ``root``: redirection targets, the paths of
    file-changing commands (``rm``, ``cp``, ``mkdir``, ``tee``, ``New-Item``...), ``git -C <dir>`` for a
    writing git command, and ``cd`` out of the worktree (a later relative write would land there; the
    Bash tool keeps its directory between calls)."""
    found: list[str] = []
    for part in split_command(cmd):
        for m in _REDIRECT_TARGET.finditer(part):
            target = m.group(1).strip("\"'")
            if _outside(target, root):
                found.append(target)
        name, args = command_name(words(part))
        if name in CD_COMMANDS:
            dest = next((a for a in args if not a.startswith("-")), "~")
            if dest != "-" and _outside(dest, root):
                found.append(dest)
        elif name in WRITE_COMMANDS:
            found += [a for a in args if not a.startswith("-") and _outside(a, root)]
        elif name == "dd":
            found += [a[3:] for a in args if a.startswith("of=") and _outside(a[3:], root)]
        elif name == "git":
            sub, cdir = _git_sub(args)
            if cdir is not None and sub not in GIT_READ and _outside(cdir, root):
                found.append(cdir)
    return found


def network_command(cmd: str) -> str:
    """The first sub-command that is a network client (``curl``, ``wget``, ``ssh``, ``Invoke-WebRequest``, a
    remote git command...), or ""."""
    for part in split_command(cmd):
        name, args = command_name(words(part))
        if name in NETWORK_COMMANDS or (name == "git" and _git_sub(args)[0] in GIT_NETWORK):
            return part
    return ""


def runs_workgang(cmd: str) -> str:
    """The first sub-command that runs the ``workgang`` CLI (directly, ``python -m workgang``, ``uv run``,
    ``uvx``, ``pipx run``), or ""."""
    for part in split_command(cmd):
        ws = words(part)
        name, args = command_name(ws)
        if name == "workgang":
            return part
        lowered = [_norm(a).rsplit("/", 1)[-1].lower() for a in args]
        for i, a in enumerate(lowered):
            prev = lowered[i - 1] if i else ""
            if prev == "-m" and (a == "workgang" or a.startswith("workgang.")):
                return part
            if (name in _LAUNCHERS and a in ("workgang", "workgang.exe")
                    and (i == 0 or prev in ("run", "exec", "--"))):
                return part
    return ""
