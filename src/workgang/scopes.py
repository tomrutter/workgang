"""Write scopes: which paths a task may change. Built for monorepos.

A scope is a list of repo-relative glob patterns, with forward slashes:

- ``packages/api/**``   everything under packages/api
- ``packages/api/``     the same (a trailing slash means the whole directory)
- ``packages/api``      the same, if it names a directory; otherwise just that file
- ``docs/*.md``         markdown files directly in docs/ (``*`` stays within one directory)
- ``**/package.json``   any package.json

An empty scope means "anywhere" (no restriction). A task's own scope wins over its plan's default.
Some paths are always writable (``scope.always`` in config, by default the task's review document).
"""
from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import PurePosixPath

DEFAULT_ALWAYS = [".workgang/reviews/**"]


def norm(path: str) -> str:
    p = path.replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def normalise_patterns(patterns: list[str] | str | None) -> list[str]:
    if not patterns:
        return []
    if isinstance(patterns, str):
        patterns = [x for x in re.split(r"[\n,]", patterns)]
    out = []
    for p in patterns:
        p = norm(str(p))
        if not p:
            continue
        if ".." in PurePosixPath(p).parts:
            raise ValueError(f"scope pattern may not contain '..': {p}")
        if p.endswith("/"):
            p += "**"
        out.append(p)
    return sorted(set(out), key=out.index)


@lru_cache(maxsize=2048)
def _regex(pattern: str) -> re.Pattern[str]:
    i, out = 0, []
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def matches(path: str, pattern: str) -> bool:
    path, pattern = norm(path), norm(pattern)
    if _regex(pattern).match(path):
        return True
    # a bare directory name covers everything beneath it
    return not any(ch in pattern for ch in "*?") and path.startswith(pattern.rstrip("/") + "/")


def in_scope(path: str, scope: list[str], always: list[str] | None = None) -> bool:
    if not scope:
        return True
    return any(matches(path, p) for p in [*scope, *(always or [])])


def outside(paths: list[str], scope: list[str], always: list[str] | None = None) -> list[str]:
    return [p for p in paths if not in_scope(p, scope, always)]


def static_prefix(pattern: str) -> str:
    """The directory part before the first wildcard: 'packages/api/**' -> 'packages/api'."""
    parts = []
    for part in norm(pattern).split("/"):
        if any(ch in part for ch in "*?["):
            break
        parts.append(part)
    return "/".join(parts)


def _prefixes_overlap(a: str, b: str) -> bool:
    if not a or not b:
        return True                      # a pattern starting with a wildcard could touch anything
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def overlap(a: list[str], b: list[str]) -> bool:
    """Conservative: could two scopes write the same file? Unscoped (empty) never counts as overlapping;
    the scheduler only keeps *scoped* tasks apart."""
    if not a or not b:
        return False
    return any(_prefixes_overlap(static_prefix(x), static_prefix(y)) for x in a for y in b)


def suggest(path: str) -> str:
    """A reasonable pattern to widen a scope for this file: its directory."""
    d = os.path.dirname(norm(path))
    return f"{d}/**" if d else norm(path)


def relative(path: str, root: str) -> str | None:
    """Repo-relative path for a tool argument (absolute or relative to the worktree), or None if outside."""
    p = path
    if not os.path.isabs(p):
        p = os.path.join(root, p)
    try:
        rel = os.path.relpath(os.path.realpath(p), os.path.realpath(root))
    except ValueError:      # different drive on Windows
        return None
    if rel.startswith(".."):
        return None
    return norm(rel)
