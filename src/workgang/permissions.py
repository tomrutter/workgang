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
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping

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
# sub-command separators: && || ; | newlines, and a lone & (not the & of 2>&1, &> or |&, nor the | of >|)
_SPLIT = re.compile(r"\s*(?:&&|\|\||;|(?<!>)\||\r?\n|\r|(?<![<>&|])&(?![&>]))\s*")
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
            covered = _bash_cover(part, allow, persistent, root, 0)
            if covered is None:
                return False, f"not in allowlist: Bash({part})", []
            used.append(covered[0])
            relied += [g for g in covered[1] if g not in relied]
        return True, ", ".join(sorted(set(used))), relied
    for pat in allow:
        if matches(pat, tool, args, root):
            return True, pat, []
    for g in persistent:
        if matches(g.pattern, tool, args, root, strict=True):
            return True, f"grant #{g.id}", [g]
    return False, f"not in allowlist: {describe(tool, args)}", []


def _vouches(parg: str, ws: list[str], program: int) -> bool:
    """Does the pattern's literal start spell the launcher's words up to and including the program it runs
    (``uv run pytest*`` for ``uv run pytest -q``)? ``uv run*`` doesn't: the wildcard would stand for the program."""
    literal = re.split(r"[*?\[]", parg, maxsplit=1)[0]
    lw = words(literal) if literal.strip() else []
    return 0 <= program < len(lw) and lw[:program + 1] == ws[:program + 1]


def _launches_ok(parg: str | None, ws: list[str], allow: list[str], grants: list["Grant"], root: Path | None,
                 depth: int) -> list["Grant"] | None:
    """The grants relied on when everything ``ws`` launches is allowed (named by the pattern ``parg`` itself, or
    covered on its own), else None."""
    try:
        launches = launched(ws)
    except Opaque:
        return None
    relied: list[Grant] = []
    for ln in launches:
        if ln.line is not None:
            subs: list[str] = split_command(ln.line)
        elif parg is not None and _vouches(parg, ws, ln.program) and not exec_risk(ln.argv)[0]:
            more = _launches_ok(None, ln.argv, allow, grants, root, depth + 1)
            if more is None:
                return None
            relied += more
            continue
        else:
            import shlex
            subs = [shlex.join(ln.argv)]
        for sub in subs:
            covered = _bash_cover(sub, allow, grants, root, depth + 1)
            if covered is None:
                return None
            relied += covered[1]
    return relied


def _bash_cover(part: str, allow: list[str], grants: list["Grant"], root: Path | None,
                depth: int) -> tuple[str, list["Grant"]] | None:
    """(the allowlist entry or grant that covers one sub-command, the grants relied on), or None. A wildcard
    never stretches over an option that runs a command or writes anywhere (:func:`exec_risk`) unless the pattern
    spells it, and what a launcher runs (``uv run X``, ``env X``, ``sh -c "X"``) must be covered too (T116)."""
    if depth > _MAX_DEPTH:
        return None
    ws = words(part)
    risk_word = exec_risk(ws)[1]
    candidates = [(p, p, None) for p in allow] + [(g.pattern, f"grant #{g.id}", g) for g in grants]
    for pattern, label, grant in candidates:
        if not matches(pattern, "Bash", {"command": part}, root, strict=grant is not None):
            continue
        if risk_word and risk_word not in pattern:
            continue
        m = _PAT.match(pattern.strip())
        relied = _launches_ok(m.group("arg") or "" if m else "", ws, allow, grants, root, depth)
        if relied is None:
            continue
        return label, ([grant] if grant is not None else []) + relied
    return None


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


def _literal_word(w: str) -> bool:
    """Can ``w`` go into a suggested pattern as itself (no glob characters a session could plant)?"""
    return bool(w) and not any(c in w for c in "*?" + _CLASS_CHARS)


def suggest_pattern(tool: str, args: dict[str, Any], root: Path | None = None) -> str:
    """A reasonable persistent-grant pattern for a refused call: the command's first one or two words, the
    file itself, or the URL's site. The user can edit it before granting. The session chose the command, so
    nothing it wrote is used as a glob (T122): a word with ``*``, ``?``, ``[``, ``]`` or ``!`` ends the stem, and
    "" (nothing suggested) comes back when no narrow pattern is left."""
    out = ""
    if tool == "Bash":
        first = (split_command(str(args.get("command", ""))) or [""])[0]
        ws = first.split()
        stem: list[str] = []
        for w in ws[:2]:
            if not _literal_word(w) or (stem and w.startswith("-")):
                break
            stem.append(w)
        out = f"Bash({' '.join(stem)}*)" if stem else ""
    elif (target := _file_arg(args)) is not None:
        rel = _rel_target(target, root) if root is not None else _norm(target)
        if rel and _literal_word(rel):
            out = f"{tool}({rel})"
    elif isinstance(url := args.get("url"), str):
        m = re.match(r"^(https?://[^/?#]+)", url)
        if m and _literal_word(m.group(1)):
            out = f"{tool}({m.group(1)}/*)"
    else:
        out = tool
    if not out:
        return ""
    try:
        return validate_pattern(out)
    except ValueError:
        return ""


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


# fnmatch reads [...] (and [!...]) as a character class: ``Bash([!z]**)`` matches nearly every command, so a grant's
# glob may use only * and ? (T122, security finding M1)
_CLASS_CHARS = "[]!"
_WILD = re.compile(r"[*?]")
_PROGRAM = re.compile(r"[^\W_]")                     # a letter or digit (any script)
_PROGRAM_WORD = re.compile(r"[\w.~/\\:+@-]+")       # how a program name or path is spelt


def _broad(ptool: str, parg: str) -> str:
    """Why a grant's glob covers (nearly) everything its tool could do, or "". Judged by what the pattern covers,
    not how it looks: it may glob only with * and ?, a Bash pattern must start with the program it runs, spelt out
    (assignments like ``CI=1`` before it are fine; a wildcard straight after the name needs two letters or digits
    before it), and a file pattern must spell part of a name, not only punctuation."""
    if any(c in parg for c in _CLASS_CHARS):
        return "uses [ ] or !, which glob a whole class of characters; grants glob only with * and ?"
    if ptool == "Bash":
        literal = _WILD.split(parg, maxsplit=1)[0]
        wild = literal != parg
        ws = literal.split()
        done = len(ws) - (1 if wild and ws and not literal[-1:].isspace() else 0)   # words not cut by a wildcard
        i = 0
        while i < done and _ASSIGN.match(ws[i]):
            i += 1
        program = ws[i] if i < len(ws) else ""
        whole = i < done                                   # ``R CMD*`` names R; ``a*`` is any program starting with a
        if (not program or program.startswith("-") or not _PROGRAM_WORD.fullmatch(program)
                or len(_PROGRAM.findall(program)) < (1 if whole else 2)):
            return "doesn't start with the program it runs; spell the command's name before any wildcard"
        return ""
    if ptool in WRITE_TOOLS and not any(re.search(r"[^\W_]{2,}", piece) for piece in _WILD.split(parg)):
        return "doesn't spell a file or folder name (two letters or digits in a row, outside the wildcards)"
    return ""


def validate_pattern(pattern: str) -> str:
    """A persistent grant's pattern, stripped, or ValueError when it is too broad to grant: a wildcard tool
    name, all of Bash, every file a write tool could touch, or a glob that covers nearly everything (:func:`_broad`)."""
    pattern = str(pattern or "").strip()
    m = _PAT.match(pattern)
    if not m:
        raise ValueError(f"not a permission pattern: {pattern!r} (use Tool or Tool(glob))")
    ptool, parg = m.group("tool"), m.group("arg")
    if any(c in ptool for c in "*?["):
        raise ValueError("a grant names one tool, without wildcards")
    example = 'Bash(make test*)' if ptool == 'Bash' else ptool + '(docs/*.md)'
    if ptool == "Bash" or ptool in WRITE_TOOLS:
        if parg is None or not parg.replace("*", "").replace("?", "").strip(" /."):
            raise ValueError(f"{pattern!r} is too broad: name the command or file, e.g. {example}")
    if parg is not None and (why := _broad(ptool, parg)):
        raise ValueError(f"{pattern!r} is too broad: it {why}, e.g. {example}")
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
# a redirection and its target: > >> >| &> &>> <> and >&file (but not the fd duplication of >&2, 2>&1 or >&-)
_REDIRECT_TARGET = re.compile(r"(?:\d*|&)(?:>>?|<>)(?P<op>[|&])?\s*(\"[^\"]*\"|'[^']*'|[^\s;&|<>()]+)")
_DISCARD = {"/dev/null", "nul", "/dev/stdout", "/dev/stderr", "$null"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_LAUNCHERS = {"uv", "uvx", "pipx", "npx", "poetry", "pdm", "hatch", "rye", "py", "python", "python3", "env"}


def words(part: str) -> list[str]:
    """A sub-command's words, quotes removed (best effort; Windows paths keep their backslashes)."""
    import shlex
    text = part.strip().lstrip("(").rstrip(")").strip()
    try:
        out = shlex.split(text, posix="\\" not in text)
    except ValueError:      # unbalanced quotes (a part cut inside a quoted string): drop the stray quotes
        out = [w.strip("\"'") for w in text.split()]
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


# ---- what a command line launches, and the forms of allowed tools that run or write anything (T116) --------
# A launcher (``uv run``, ``npx``, ``env``, ``xargs``, ``sh -c``...) runs another command. Workgang treats it as
# transparent: what it launches must be allowed on its own, and the restricted checks (network, outside writes,
# the workgang CLI) look at it too. Some options of otherwise harmless tools run a command or write any file
# (``git rebase --exec``, ``git -c alias.x=!sh``, ``git log --output=<file>``); an allowlist wildcard never
# stretches over them, and the restricted profile refuses them outright. Anything the parser can't see through
# (an encoded PowerShell command, a program named by a variable, nesting deeper than _MAX_DEPTH) fails closed.
_MAX_DEPTH = 4
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash", "fish", "busybox"}
POWERSHELLS = {"powershell", "pwsh"}
_PS_VALUE = {"-executionpolicy", "-ep", "-windowstyle", "-workingdirectory", "-wd", "-configurationname",
             "-outputformat", "-of", "-inputformat", "-if", "-version", "-psconsolefile", "-custompipename",
             "-settingsfile"}
# value-taking options of the launchers that run a program after their own options
_UV_VALUE = {"--with", "-w", "--with-editable", "--with-requirements", "--python", "-p", "--directory",
             "--project", "--package", "--extra", "--group", "--only-group", "--no-group", "--no-extra", "--env-file",
             "--index", "--default-index", "--index-url", "-i", "--extra-index-url", "--find-links", "-f",
             "--config-file", "--cache-dir", "--exclude-newer", "--prerelease", "--resolution", "--link-mode",
             "--refresh-package", "--upgrade-package", "-P", "--reinstall-package", "--no-binary-package",
             "--no-build-package", "--python-platform", "--color", "--keyring-provider", "--allow-insecure-host",
             "--index-strategy", "--config-setting", "-C", "--fork-strategy", "--python-preference", "--from"}
_NPX_VALUE = {"-p", "--package", "--registry", "--cache", "--userconfig", "--prefix", "--workspace", "-w"}
_PIPX_VALUE = {"--spec", "--python", "--pip-args", "--index-url", "-i"}
_XARGS_VALUE = {"-I", "-n", "-L", "-P", "-d", "-E", "-s", "-a", "--arg-file", "--delimiter", "--max-args",
                "--max-procs", "--replace", "--max-lines", "--eof", "--max-chars", "--process-slot-var"}
_PREFIX_VALUE = {"nice": {"-n", "--adjustment"}, "timeout": {"-s", "--signal", "-k", "--kill-after"},
                 "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
                 "ionice": {"-c", "-n", "-p", "--class", "--classdata"},
                 "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "-T"}, "doas": {"-u", "-C"},
                 "time": {"-f", "--format", "-o", "--output"}, "nohup": set(), "exec": {"-a"}, "builtin": set(),
                 "command": set(), "chronic": set(), "caffeinate": {"-t", "-w"}}
# programs that run what follows their options as a whole command line, not an argv
_WATCH_VALUE = {"-n", "--interval", "-d", "--differences", "-q", "--equexit"}

# git: options that run a command or write a file, per subcommand; long options also by unambiguous prefix
_GIT_EXEC_LONG = {"rebase": ("exec",), "grep": ("open-files-in-pager",), "fetch": ("upload-pack",),
                  "pull": ("upload-pack",), "clone": ("upload-pack", "template"), "ls-remote": ("upload-pack",),
                  "push": ("receive-pack", "exec"), "archive": ("exec", "remote", "output"),
                  "send-pack": ("receive-pack", "exec"), "fetch-pack": ("upload-pack", "exec"),
                  "difftool": ("extcmd", "tool"), "mergetool": ("tool",), }
_GIT_EXEC_SHORT = {"rebase": "x", "grep": "O", "clone": "u", "ls-remote": "u", "difftool": "x", "archive": "o"}
_GIT_ALWAYS_LONG = ("output", "ext-diff", "textconv")       # diff, log, show, format-patch, range-diff...
_GIT_EXEC_SUBS = {"filter-branch", "filter-repo", "difftool", "mergetool", "instaweb", "web--browse",
                  "credential", "daemon", "shell", "upload-pack", "receive-pack", "remote-ext", "p4", "svn",
                  "cvsserver", "cvsimport", "send-email", "request-pull"}
_GIT_GLOBAL_VALUE = {"-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--attr-source"}
# keys a ``git -c`` may set; anything else can name a program (core.pager, core.sshCommand, alias.x=!...,
# core.hooksPath, core.fsmonitor, filter.*, diff.*.textconv, credential.helper, include.path...)
SAFE_GIT_CONFIG = ("user.name", "user.email", "color.*", "advice.*", "core.quotepath", "core.autocrlf",
                   "core.safecrlf", "core.filemode", "core.ignorecase", "core.longpaths", "core.abbrev",
                   "init.defaultbranch", "commit.gpgsign", "tag.gpgsign", "merge.conflictstyle", "diff.noprefix",
                   "diff.renames", "diff.algorithm", "pull.rebase", "pull.ff", "rebase.autosquash",
                   "rebase.autostash", "column.ui", "log.decorate", "status.showuntrackedfiles", "gc.auto",
                   "i18n.*", "protocol.version", "maintenance.auto")
_GIT_CONFIG_READ = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "-l", "--list", "get", "list",
                    "--get-color", "--get-colorbool"}
# environment variables that make a program load or run something else
_RISKY_ENV = {"PAGER", "EDITOR", "VISUAL", "BASH_ENV", "ENV", "PROMPT_COMMAND", "NODE_OPTIONS", "PERL5OPT",
              "RUBYOPT", "PYTHONSTARTUP", "PYTHONINSPECT", "SHELLOPTS", "BASHOPTS", "PS4", "IFS", "MANPAGER",
              "BROWSER", "SSH_ASKPASS", "SUDO_ASKPASS", "npm_config_script_shell", "NPM_CONFIG_SCRIPT_SHELL"}
_SAFE_GIT_ENV = {"GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE", "GIT_COMMITTER_NAME",
                 "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE", "GIT_TERMINAL_PROMPT", "GIT_MERGE_AUTOEDIT",
                 "GIT_OPTIONAL_LOCKS", "GIT_FLUSH", "GIT_TRACE", "GIT_PROGRESS_DELAY"}
_HARMLESS_PROGRAM = {"", "true", ":", "cat"}
_EDITOR_ENV = {"GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_PAGER", "PAGER", "EDITOR", "VISUAL", "MANPAGER"}
_NPM_RISKY = ("script-shell", "prefix", "userconfig", "globalconfig", "node-options", "call", "shell")


class Opaque(ValueError):
    """A command line whose launched commands can't be worked out (fail closed)."""


@dataclass
class Launch:
    """One command a sub-command launches: ``argv`` (``program`` is the index in the launcher's words of the
    program it runs, or -1 when the argv isn't a plain slice of them), or ``line``, a whole command line
    (``sh -c``, ``cmd /c``, ``env -S``, ``npx -c``)."""
    argv: list[str] = field(default_factory=list)
    program: int = -1
    line: str | None = None


def _skip_opts(ws: list[str], i: int, value_opts: set[str] | frozenset[str], stop_at_dashdash: bool = True) -> int:
    """The index of the first word from ``i`` that isn't an option (or an option's value)."""
    while i < len(ws):
        a = ws[i]
        if a == "--" and stop_at_dashdash:
            return i + 1
        if not a.startswith("-") or a == "-":
            return i
        i += 2 if (a in value_opts and "=" not in a) else 1
    return i


def _argv(ws: list[str], i: int, end: int | None = None, start: int | None = None) -> list[Launch]:
    end = len(ws) if end is None else end
    return [Launch(ws[i if start is None else start:end], i)] if i < end else []


def _line_after(ws: list[str], i: int) -> list[Launch]:
    return [Launch(line=" ".join(ws[i:]))] if i < len(ws) else []


def _launch_offset(ws: list[str]) -> int:
    i = 0
    while i < len(ws) and _ASSIGN.match(ws[i]):
        i += 1
    return i


def launched(ws: list[str]) -> list[Launch]:
    """What a sub-command (its words) launches: [] when it isn't a launcher. Raises :class:`Opaque` when the
    launched command can't be worked out."""
    base = _launch_offset(ws)
    name, args = command_name(ws)
    if not name:
        return []
    off = base + 1                         # args[k] is ws[off + k]
    if name in SHELLS:
        if name == "busybox" and args and args[0] in SHELLS:
            return [Launch(x.argv, x.program + off if x.program >= 0 else -1, x.line) for x in launched(ws[off:])]
        inline, k = False, 0
        while k < len(args):
            a = args[k]
            if a in ("-o", "+o", "--rcfile", "--init-file", "-O", "+O") and k + 1 < len(args):
                k += 2
                continue
            if a == "--":
                k += 1
                break
            if (a.startswith("-") or a.startswith("+")) and len(a) > 1:
                if not a.startswith("--") and "c" in a[1:]:
                    inline = True
                k += 1
                continue
            break
        if inline:
            return [Launch(line=args[k])] if k < len(args) else []
        return []                          # runs a script file (or stdin): the shell itself must be allowed
    if name == "cmd":
        for k, a in enumerate(args):
            low = a.lower()
            if low[:2] in ("/c", "/k", "/r"):
                rest = [a[2:]] if len(a) > 2 else []
                return _line_after(rest + args[k + 1:], 0)
        return []
    if name in POWERSHELLS:
        k = 0
        while k < len(args):
            low = args[k].lower()
            if low.startswith("-") and len(low) > 1:
                if "-encodedcommand".startswith(low) or low in ("-ec", "-encodedarguments", "-ea"):
                    raise Opaque(f"{name} {args[k]}: an encoded command can't be checked")
                if "-command".startswith(low):
                    return _line_after(args, k + 1)
                if "-file".startswith(low) or low == "-f":
                    return []
                k += 2 if low in _PS_VALUE else 1
                continue
            return _line_after(args, k)    # a bare command after the options
        return []
    if name == "env":
        k = 0
        while k < len(args):
            a = args[k]
            if a in ("-S", "--split-string") or a.startswith("--split-string="):
                text = a.split("=", 1)[1] if "=" in a else (args[k + 1] if k + 1 < len(args) else "")
                rest = args[k + 2:] if "=" not in a else args[k + 1:]
                return _line_after([text, *rest], 0)
            if a.startswith("-S") and len(a) > 2:
                return _line_after([a[2:], *args[k + 1:]], 0)
            if a in ("-u", "--unset", "-C", "--chdir", "-P"):
                k += 2
                continue
            if a == "--":
                k += 1
                break
            if a.startswith("-") and len(a) > 1:
                k += 1
                continue
            break
        start = k
        while k < len(args) and _ASSIGN.match(args[k]):
            k += 1
        return _argv(ws, off + k, start=off + start) if k < len(args) else []
    if name in ("uv", "uvx"):
        if name == "uv":
            if args[:1] == ["run"]:
                k = _skip_opts(args, 1, _UV_VALUE)
                if any(a in ("-m", "--module") for a in args[1:k]):      # uv run -m <module>: python -m
                    return [Launch(["python", "-m", *args[k:]])] if k < len(args) else []
                return _argv(ws, off + k)
            if args[:2] == ["tool", "run"]:
                return _argv(ws, off + _skip_opts(args, 2, _UV_VALUE))
            return []
        return _argv(ws, off + _skip_opts(args, 0, _UV_VALUE))
    if name in ("npx", "bunx") or (name in ("npm", "pnpm", "yarn", "bun") and args[:1] in (["exec"], ["x"], ["dlx"])):
        first = 0 if name in ("npx", "bunx") else 1
        k = first
        while k < len(args):
            a = args[k]
            if a in ("-c", "--call") or a.startswith("--call="):
                return [Launch(line=a.split("=", 1)[1] if "=" in a else (args[k + 1] if k + 1 < len(args) else ""))]
            if a == "--":
                k += 1
                break
            if a.startswith("-") and len(a) > 1:
                k += 2 if (a in _NPX_VALUE and "=" not in a) else 1
                continue
            break
        return _argv(ws, off + k)
    if name == "pipx" and args[:1] == ["run"]:
        return _argv(ws, off + _skip_opts(args, 1, _PIPX_VALUE))
    if name in ("poetry", "pdm", "hatch", "rye") and args[:1] == ["run"]:
        return _argv(ws, off + _skip_opts(args, 1, {"-p", "--project", "-e", "--env", "--venv"}))
    if name == "xargs":
        k = 0
        while k < len(args):
            a = args[k]
            if a == "--":
                k += 1
                break
            if not a.startswith("-") or a == "-":
                break
            k += 2 if (a in _XARGS_VALUE and "=" not in a) else 1
        return _argv(ws, off + k)
    if name == "find":
        out: list[Launch] = []
        k = 0
        while k < len(args):
            if args[k] in ("-exec", "-execdir", "-ok", "-okdir"):
                j = k + 1
                while j < len(args) and args[j] not in (";", "\\;", "+"):
                    j += 1
                out += _argv(ws, off + k + 1, off + j)
                k = j
            k += 1
        return out
    if name == "watch":
        return _line_after(args, _skip_opts(args, 0, _WATCH_VALUE))
    if name in _PREFIX_VALUE:
        if name == "command" and any(a in ("-v", "-V") for a in args[:1]):
            return []
        k = _skip_opts(args, 0, _PREFIX_VALUE[name])
        if name == "timeout" and k < len(args):
            k += 1                         # the duration
        return _argv(ws, off + k)
    return []


def _long_hits(arg: str, names: tuple[str, ...], prefixes: bool = True) -> str:
    """``arg`` if it is one of these long options (with or without =), or with ``prefixes`` an abbreviation
    git's option parser would expand to one (``git rebase --exe``)."""
    if not arg.startswith("--") or len(arg) < 4:
        return ""
    opt = arg[2:].split("=", 1)[0].lower()
    return arg if any(n == opt or (prefixes and n.startswith(opt)) for n in names) else ""


def _git_config_key_risky(key: str) -> bool:
    key = key.split("=", 1)[0].strip().lower()
    return not any(fnmatch.fnmatchcase(key, p) for p in SAFE_GIT_CONFIG)


def _git_risk(args: list[str]) -> tuple[str, str]:
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-c":
            key = args[i + 1] if i + 1 < len(args) else ""
            if _git_config_key_risky(key):
                return f"git -c {key.split('=', 1)[0]} can make git run a program", "-c"
            i += 2
            continue
        if a.startswith("--config-env") or (a.startswith("--exec-path") and "=" in a):
            return f"git {a.split('=', 1)[0]} can make git run a program", a.split("=", 1)[0]
        if a in _GIT_GLOBAL_VALUE:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        break
    if i >= len(args):
        return "", ""
    sub, rest = args[i].lower(), args[i + 1:]
    if sub in _GIT_EXEC_SUBS:
        return f"git {sub} runs other programs", sub
    if sub == "submodule" and "foreach" in rest:
        return "git submodule foreach runs a command", "foreach"
    if sub == "bisect" and rest[:1] == ["run"]:
        return "git bisect run runs a command", "run"
    if sub == "config" and not any(r.lower() in _GIT_CONFIG_READ for r in rest):
        return "git config writes git's configuration, outside the worktree, and can name programs", "config"
    longs = _GIT_EXEC_LONG.get(sub, ())
    short = _GIT_EXEC_SHORT.get(sub, "")
    for r in rest:
        if hit := (_long_hits(r, longs) or _long_hits(r, _GIT_ALWAYS_LONG, prefixes=False)):
            return f"git {sub} {hit.split('=', 1)[0]} runs a command or writes a file anywhere", hit.split("=", 1)[0]
        if short and r.startswith("-") and not r.startswith("--") and short in r[1:]:
            return f"git {sub} -{short} runs a command", f"-{short}"
    return "", ""


def _npm_risk(args: list[str]) -> tuple[str, str]:
    for a in args:
        if a == "--":
            break
        if hit := _long_hits(a, _NPM_RISKY):
            return f"npm {hit.split('=', 1)[0]} changes which program or package runs", hit.split("=", 1)[0]
        if a == "-C":
            return "npm -C runs another folder's package", "-C"
    return "", ""


def _env_risk(ws: list[str]) -> tuple[str, str]:
    for w in ws[:_launch_offset(ws)]:
        var, _, value = w.partition("=")
        up = var.upper()
        if up in _EDITOR_ENV and value.strip("\"'") in _HARMLESS_PROGRAM:
            continue
        if (up in _RISKY_ENV or var in _RISKY_ENV or up.startswith(("LD_", "DYLD_"))
                or (up.startswith("GIT_") and up not in _SAFE_GIT_ENV)):
            return f"{var}=... makes the program load or run something else", var
    return "", ""


def exec_risk(ws: list[str]) -> tuple[str, str]:
    """(why, the word that does it) when a sub-command uses a form of an otherwise ordinary tool that runs an
    arbitrary command or writes any file: ``git rebase --exec``, ``git -c core.pager=...``, ``git log
    --output=...``, ``npm run --script-shell``, ``GIT_PAGER=sh git log``... ("", "") otherwise."""
    why = _env_risk(ws)
    if why[0]:
        return why
    name, args = command_name(ws)
    if any(c in name for c in "$%`"):
        return f"the program is named by a variable ({name})", name
    if name == "git":
        return _git_risk(args)
    if name in ("npm", "pnpm", "yarn"):
        return _npm_risk(args)
    return "", ""


def simple_commands(cmd: str) -> list[list[str]]:
    """The simple commands of a command line as word lists, quotes understood (unlike :func:`split_command`):
    ``;``, ``&&``, ``||``, ``|``, ``&`` and newlines outside quotes separate commands, redirections and their
    targets are dropped. Raises :class:`Opaque` on unbalanced quotes."""
    import shlex
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|<>()\n\r")
    lex.whitespace = " \t"
    lex.whitespace_split = True
    lex.commenters = ""
    if re.search(r"\\[A-Za-z0-9_.$ -]", cmd):      # Windows paths: backslashes are separators, not escapes
        lex.escape = ""
    try:
        tokens = list(lex)
    except ValueError as e:
        raise Opaque(f"can't parse the command line: {e}") from e
    out: list[list[str]] = [[]]
    skip = False
    for t in tokens:
        if t and all(c in ";&|<>()\n\r" for c in t):
            if "<" in t or ">" in t:
                skip = True                           # the next word is the target (a file, or the 1 of >&1)
                if out[-1] and out[-1][-1].isdigit():
                    out[-1].pop()                     # the 2 of 2>&1
                continue
            out.append([])
            continue
        if skip:
            skip = False
            continue
        out[-1].append(t)
    return [c for c in out if c]


def expand(cmd: str) -> tuple[list[list[str]], str]:
    """Every simple command a command line runs, as word lists: its own and, recursively, what launchers among
    them launch. The second item says why the line can't be fully seen through ("" when it can)."""
    found: list[list[str]] = []
    problem = ""

    def walk(line: str, depth: int) -> None:
        nonlocal problem
        if depth > _MAX_DEPTH:
            problem = problem or f"launchers nested more than {_MAX_DEPTH} deep"
            return
        try:
            cmds = simple_commands(line)
        except Opaque as e:
            problem = problem or str(e)
            return
        for ws in cmds:
            visit(ws, depth)

    def visit(ws: list[str], depth: int) -> None:
        nonlocal problem
        found.append(ws)
        if depth > _MAX_DEPTH:
            problem = problem or f"launchers nested more than {_MAX_DEPTH} deep"
            return
        try:
            for ln in launched(ws):
                if ln.line is not None:
                    walk(ln.line, depth + 1)
                else:
                    visit(ln.argv, depth + 1)
        except Opaque as e:
            problem = problem or str(e)

    walk(cmd, 0)
    return found, problem


def _command_words(cmd: str) -> list[list[str]]:
    """The word lists the restricted checks look at: each :func:`split_command` part as before, plus everything
    :func:`expand` finds (so a launched command is checked too)."""
    return [words(p) for p in split_command(cmd)] + expand(cmd)[0]


def risky_command(cmd: str) -> str:
    """Why a command line, or a command it launches, runs or writes something its allowlist entry can't show
    (:func:`exec_risk`), or why it can't be seen through; "" when neither."""
    cmds, problem = expand(cmd)
    for ws in cmds:
        why, _ = exec_risk(ws)
        if why:
            return why
    return problem


# variables in a write target (T123, security finding M2): $NAME, ${NAME}, $env:NAME (PowerShell), %NAME% (cmd)
_VAR_REF = re.compile(r"\$\{(?P<brace>[A-Za-z_][A-Za-z0-9_]*)\}|\$env:(?P<ps>[A-Za-z_][A-Za-z0-9_]*)"
                      r"|\$(?P<sh>[A-Za-z_][A-Za-z0-9_]*)|%(?P<cmd>[A-Za-z_][A-Za-z0-9_()]*)%", re.I)
_WINDOWS_ABS = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
_UNEXPANDED = re.compile(r"\$|%[^%\s]+%")


def _lookup(env: Mapping[str, str], name: str, fold: bool) -> str | None:
    if name in env:
        return env[name]
    if fold or os.name == "nt":            # cmd and PowerShell variables ignore case; so does Windows
        low = name.lower()
        return next((v for k, v in env.items() if k.lower() == low), None)
    return None


def expand_target(target: str, root: Path, env: Mapping[str, str] | None = None) -> str | None:
    """A write target with ``~``, ``$HOME``, ``${HOME}``, ``$env:USERPROFILE``, ``%USERPROFILE%`` and the session's
    other variables expanded from ``env`` (the environment the session runs with), ``$PWD``/``%CD%`` as the
    worktree; None when it names a variable the session's environment doesn't have (``$X`` set earlier on the
    command line, ``$1``, ``${X:-y}``): the caller treats that as outside. ``$PWD`` stands for the worktree because
    a ``cd`` out of it is refused."""
    env = os.environ if env is None else env
    missing = False

    def repl(m: re.Match[str]) -> str:
        nonlocal missing
        name = m.group("brace") or m.group("ps") or m.group("sh") or m.group("cmd")
        here = name.upper() == "CD" if m.group("cmd") else (name.upper() if m.group("ps") else name) == "PWD"
        if here:
            return str(root)
        value = _lookup(env, name, fold=bool(m.group("ps") or m.group("cmd")))
        if value is None:
            missing = True
            return ""
        return value

    t = _VAR_REF.sub(repl, target)
    if missing or _UNEXPANDED.search(t):
        return None
    if t == "~" or t.startswith(("~/", "~\\")):
        home = _lookup(env, "HOME", False) or _lookup(env, "USERPROFILE", True)
        if not home:
            return None
        t = home + t[1:]
    elif t.startswith("~"):
        t2 = os.path.expanduser(t)          # ~user
        if t2 == t:
            return None
        t = t2
    return t


def _glob_base(t: str) -> str:
    """The fixed folder a glob target starts from (``/tmp/*`` -> ``/tmp/``, ``*.pyc`` -> ``""``), or ``t``."""
    m = re.search(r"[*?\[]", t)
    if not m:
        return t
    head = t[:m.start()]
    cut = max(head.rfind("/"), head.rfind("\\"))
    return head[:cut + 1] if cut >= 0 else ""


def _outside(target: str, root: Path, env: Mapping[str, str] | None = None) -> bool:
    """Is ``target`` (absolute, ``~``-relative or relative to the worktree) outside ``root``? Variables are expanded
    from the session's environment (:func:`expand_target`); one it can't expand counts as outside, and a glob is
    judged by the folder it starts from."""
    t = target.strip()
    if not t or t.lower() in _DISCARD:
        return False
    expanded = expand_target(t, root, env)
    if expanded is None:
        return True
    t = _glob_base(expanded)
    if not t:
        return False
    if os.name != "nt" and _WINDOWS_ABS.match(t):
        return True                     # C:\... or \\server\...: never inside a POSIX worktree
    return not inside(t, root)


# options whose value is a file or folder the program writes (checked like a redirection target)
WRITE_OPTIONS = {"--output", "--output-file", "--outfile", "--out-file", "--output-dir", "--output-directory",
                 "--out-dir", "--outdir", "--log-file", "--cache-dir", "--basetemp", "--junitxml", "--junit-xml",
                 "--report-log", "--resultlog", "--html", "--json-report-file", "--target-dir", "--debug-file"}
_WRITE_SHORT = {"git": {"-o"}, "ruff": {"-o"}, "curl": {"-o"}, "wget": {"-O", "-P"},
                "sort": {"-o"}, "gcc": {"-o"}, "cc": {"-o"}}
# programs that rewrite the paths they are given (``ruff format x``, ``ruff check --fix x``, ``sed -i``...)
_REWRITES = {"ruff": lambda a: "format" in a or any(x.startswith("--fix") for x in a), "black": lambda a: True,
             "isort": lambda a: True, "autopep8": lambda a: "-i" in a or "--in-place" in a,
             "prettier": lambda a: "--write" in a or "-w" in a,
             "sed": lambda a: any(x == "-i" or x.startswith("-i") or x.startswith("--in-place") for x in a),
             "perl": lambda a: any(x.startswith("-") and not x.startswith("--") and "i" in x[1:] for x in a)}


def _option_targets(name: str, args: list[str]) -> list[str]:
    """Paths given to options that name what a program writes: ``--output=x``, ``--basetemp x``, ``git
    format-patch -o dir``, ``pytest --cov-report=html:dir``, ``-o cache_dir=x``..."""
    out: list[str] = []
    short = _WRITE_SHORT.get(name, set())
    for i, a in enumerate(args):
        nxt = args[i + 1] if i + 1 < len(args) else ""
        opt, eq, val = a.partition("=")
        if opt.lower() in WRITE_OPTIONS or (name == "mypy" and opt.endswith("-report")):
            out.append(val if eq else nxt)
        elif a in short:
            out.append(nxt)
        elif (k := next((x for x in short if len(a) > len(x) and a.startswith(x)), None)) is not None:
            out.append(a[len(k):].removeprefix("="))      # -o/tmp/x, -o=/tmp/x
        elif a.startswith("-") and not a.startswith("--") and a[1:].isalpha() and any(a.endswith(x[1:]) for x in short):
            out.append(nxt)                                # bundled: curl -sSLo /tmp/x, wget -qO /tmp/x
        elif opt == "--cov-report" and ":" in (val if eq else nxt):
            out.append((val if eq else nxt).split(":", 1)[1])
        elif a in ("-o", "--override-ini") or opt == "--override-ini":
            ini = val if opt == "--override-ini" and eq else nxt
            if ini.split("=", 1)[0].strip() in ("cache_dir", "junit_logging", "log_file"):
                out.append(ini.split("=", 1)[1] if "=" in ini else "")
    return [t for t in out if t]


def _git_write_targets(args: list[str]) -> list[str]:
    """Paths a git command creates outside the repository: ``worktree add <path>``, ``init <path>``, ``clone
    <src> <path>``, ``bundle create <file>``."""
    i = _skip_opts(args, 0, _GIT_GLOBAL_VALUE | {"-c"}, stop_at_dashdash=False)
    sub, rest = (args[i].lower(), args[i + 1:]) if i < len(args) else ("", [])
    pos = [a for a in rest if not a.startswith("-")]
    if sub == "worktree" and pos[:1] == ["add"]:
        return pos[1:2]
    if sub == "init":
        return pos[:1]
    if sub == "clone":
        return pos[1:2]
    if sub == "bundle" and pos[:1] == ["create"]:
        return pos[1:2]
    return []


def _outside_in(ws: list[str], root: Path, env: Mapping[str, str] | None = None) -> list[str]:
    found: list[str] = []
    name, args = command_name(ws)
    if name in CD_COMMANDS:
        dest = next((a for a in args if not a.startswith("-")), "~")
        if dest != "-" and _outside(dest, root, env):
            found.append(dest)
    elif name in WRITE_COMMANDS:
        found += [a for a in args if not a.startswith("-") and _outside(a, root, env)]
    elif name == "dd":
        found += [a[3:] for a in args if a.startswith("of=") and _outside(a[3:], root, env)]
    elif name == "git":
        sub, cdir = _git_sub(args)
        if cdir is not None and sub not in GIT_READ and _outside(cdir, root, env):
            found.append(cdir)
        found += [t for t in _git_write_targets(args) if _outside(t, root, env)]
    elif name in _REWRITES and _REWRITES[name](args):
        found += [a for a in args if not a.startswith("-") and _outside(a, root, env)]
    found += [t for t in _option_targets(name, args) if _outside(t, root, env)]
    return found


def outside_writes(cmd: str, root: Path, env: Mapping[str, str] | None = None) -> list[str]:
    """What a command line visibly writes, or moves into, outside ``root``: redirection targets, the paths of
    file-changing commands (``rm``, ``cp``, ``mkdir``, ``tee``, ``New-Item``...), output options (``--output``,
    ``pytest --basetemp``...), ``git -C <dir>`` for a writing git command, and ``cd`` out of the worktree (a
    later relative write would land there; the Bash tool keeps its directory between calls). Commands that
    launchers run (``uv run``, ``env``, ``sh -c``...) are checked too. Variables in a target are expanded from
    ``env``, the session's environment (default: Workgang's own); a target with any other variable counts as
    outside (T123)."""
    found: list[str] = []
    for part in split_command(cmd):
        for m in _REDIRECT_TARGET.finditer(part):
            target = m.group(2).strip("\"'")
            if m.group("op") == "&" and (target.isdigit() or target == "-"):
                continue                                  # >&2, 2>&1, >&-: fd duplication, not a file
            if _outside(target, root, env):
                found.append(target)
    for ws in _command_words(cmd):
        found += [t for t in _outside_in(ws, root, env) if t not in found]
    return found


# network clients' options that take the address from somewhere a check can't read (T124, security finding M3)
_HIDDEN_TARGET = {"curl": ({"-K", "--config"}, "K"), "wget": ({"-i", "--input-file", "-e", "--execute", "--config"}, "ie"),
                  "aria2c": ({"-i", "--input-file", "--conf-path"}, "i")}
_HIDDEN_ENV = {"CURL_HOME", "WGETRC", "XDG_CONFIG_HOME"}        # where curl's .curlrc and wget's wgetrc are read


def hidden_target(cmd: str) -> str:
    """The first sub-command (launched ones included) whose network client reads where to connect from a file or
    from stdin (``curl -K req.cfg``, ``wget -i urls.txt``, ``CURL_HOME=. curl x``), or ""."""
    for ws in _command_words(cmd):
        name, args = command_name(ws)
        if name not in _HIDDEN_TARGET:
            continue
        if any(w.partition("=")[0].upper() in _HIDDEN_ENV for w in ws[:_launch_offset(ws)]):
            return " ".join(ws)
        longs, shorts = _HIDDEN_TARGET[name]
        for a in args:
            if a == "--":
                break
            if a.partition("=")[0] in longs:
                return " ".join(ws)
            # -K file, -Kfile, or bundled as in -sK (the letter anywhere in a bundle of letters: fail closed)
            if shorts and a.startswith("-") and not a.startswith("--") and len(a) > 1 and (
                    a[1] in shorts or (a[1:].isalnum() and any(c in a[1:] for c in shorts))):
                return " ".join(ws)
    return ""


def network_command(cmd: str) -> str:
    """The first sub-command that is a network client (``curl``, ``wget``, ``ssh``, ``Invoke-WebRequest``, a
    remote git command...), or ""."""
    for ws in _command_words(cmd):
        name, args = command_name(ws)
        if name in NETWORK_COMMANDS or (name == "git" and _git_sub(args)[0] in GIT_NETWORK):
            return " ".join(ws)
    return ""


def runs_workgang(cmd: str) -> str:
    """The first sub-command that runs the ``workgang`` CLI (directly, ``python -m workgang``, ``uv run``,
    ``uvx``, ``pipx run``), or ""."""
    for ws in _command_words(cmd):
        part = " ".join(ws)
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
