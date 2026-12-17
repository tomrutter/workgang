"""Allowlist matching for unattended sessions.

A pattern is either a bare tool name (``Edit``) or ``Tool(glob)``. For Bash the glob is matched
against each sub-command of a compound command (split on ``&&``, ``||``, ``;``, ``|``), so
``git add . && rm -rf x`` needs both halves allowed. For file tools the glob is matched against
the path relative to the worktree, and any path outside the worktree is always refused.
"""
from __future__ import annotations

import fnmatch
import os
import re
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
_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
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
    try:
        p = Path(path)
        if not p.is_absolute():
            p = root / p
        real = os.path.realpath(p)
        return os.path.commonpath([real, os.path.realpath(root)]) == os.path.realpath(root)
    except ValueError:  # different drives on Windows
        return False


def matches(pattern: str, tool: str, args: dict[str, Any], root: Path | None = None) -> bool:
    m = _PAT.match(pattern.strip())
    if not m:
        return False
    ptool, parg = m.group("tool"), m.group("arg")
    if not fnmatch.fnmatchcase(tool, ptool):
        return False
    if parg is None:
        return True
    if tool == "Bash":
        cmd = str(args.get("command", "")).strip()
        parts = [p for p in _SPLIT.split(cmd) if p]
        return bool(parts) and all(fnmatch.fnmatchcase(p, parg) for p in parts)
    target = _file_arg(args)
    if target is None:
        return False
    if root is not None:
        p = Path(target)
        if p.is_absolute():
            try:
                target = os.path.relpath(p, root)
            except ValueError:
                return False
    return fnmatch.fnmatchcase(_norm(target), _norm(parg))


def check(tool: str, args: dict[str, Any], allow: list[str], root: Path | None,
          scope: list[str] | None = None, always: list[str] | None = None) -> tuple[bool, str]:
    """Return (allowed, reason). File writes must stay inside the worktree and the task's write scope."""
    if root is not None and tool in WRITE_TOOLS:
        target = _file_arg(args)
        if target is not None and not inside(target, root):
            return False, f"{tool} outside the task worktree: {target}"
        if target is not None and scope:
            rel = scopes.relative(target, str(root))
            if rel is not None and not scopes.in_scope(rel, scope, always):
                return False, f"{SCOPE_REASON}: {rel}"
    if tool == "Bash":
        cmd = str(args.get("command", ""))
        if not cmd.strip():
            return False, "empty command"
        if "$(" in cmd or "`" in cmd:
            return False, f"command substitution needs approval: {cmd}"
    if tool == "Bash":
        parts = [x for x in _SPLIT.split(str(args.get("command", "")).strip()) if x]
        used = []
        for part in parts:
            pat = next((p for p in allow if matches(p, "Bash", {"command": part}, root)), None)
            if pat is None:
                return False, f"not in allowlist: Bash({part})"
            used.append(pat)
        return True, ", ".join(sorted(set(used)))
    for pat in allow:
        if matches(pat, tool, args, root):
            return True, pat
    return False, f"not in allowlist: {describe(tool, args)}"


def request_payload(tool: str, args: dict[str, Any], reason: str, root: Path | None) -> dict[str, Any]:
    """What goes into the inbox when a call is refused."""
    payload: dict[str, Any] = {"tool": tool, "input": args, "reason": reason, "describe": describe(tool, args),
                               "suggest": suggest_pattern(tool, args)}
    if reason.startswith(SCOPE_REASON):
        rel = reason.split(": ", 1)[1]
        payload.update({"scope": True, "path": rel, "suggest_scope": scopes.suggest(rel)})
    return payload


def suggest_pattern(tool: str, args: dict[str, Any]) -> str:
    """A reasonable 'allow always' pattern for a refused call."""
    if tool == "Bash":
        first = _SPLIT.split(str(args.get("command", "")).strip())[0]
        words = first.split()
        stem = " ".join(words[:2]) if len(words) > 1 and not words[1].startswith("-") else (words[0] if words else "")
        return f"Bash({stem}*)"
    return tool
