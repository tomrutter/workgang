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
import tempfile
import unicodedata
from functools import lru_cache
from pathlib import Path, PurePosixPath

DEFAULT_ALWAYS = [".workgang/reviews/**"]

# Control files (security finding H4, T120): files that change what later sessions, the merge gate or git itself
# may do once they reach main. A task whose diff touches one never counts as docs-only, and it lands only after a
# person approves those exact changes at the merge gate (``merge.MergeOps.control_pending``). This is the one
# list; docs/security-profiles.md describes it. Matched like scope patterns, always ignoring case.
CONTROL_FILES = (
    "**/.claude/**",          # Claude Code settings (hooks, env, apiKeyHelper, MCP switches), commands, agents
    ".mcp.json",              # MCP servers Claude Code starts as processes
    ".workgang/**",           # config.toml (profile, allowlists, require_key, sandbox image), context, plans, goals
    "**/.gitattributes",      # filters and merge drivers
    ".gitmodules",            # submodule URLs
    ".githooks/**",           # shared git hooks
    ".husky/**",
    ".github/workflows/**",   # CI that runs with the repository's secrets
)
# Written by review, plan and grill sessions as their normal output; not control files.
CONTROL_EXEMPT = (".workgang/reviews/**",)


def nfc(text: str) -> str:
    """Unicode NFC: macOS hands out file names decomposed (NFD), git and agents usually send them composed."""
    return unicodedata.normalize("NFC", text)


@lru_cache(maxsize=64)
def _probe_case_insensitive(root: str) -> bool:
    try:
        with tempfile.NamedTemporaryFile(prefix=".wgCaseProbe", dir=root) as f:
            name = Path(f.name)
            return name.with_name(name.name.swapcase()).exists()
    except OSError:
        return False


def case_insensitive(root: str | os.PathLike[str] | None) -> bool:
    """Does the filesystem holding ``root`` treat ``A`` and ``a`` as one file? Probed once per folder (a temporary
    file), on every OS: APFS and NTFS usually do, ext4 doesn't, and any of them can be set up the other way.
    ``WORKGANG_CASE_FOLD=1``/``0`` overrides it (tests use this to simulate the other kind)."""
    forced = os.environ.get("WORKGANG_CASE_FOLD", "")
    if forced in ("0", "1"):
        return forced == "1"
    if not root or not os.path.isdir(root):
        return False
    return _probe_case_insensitive(os.path.realpath(root))


def fold(text: str, ci: bool) -> str:
    """The form two paths are compared in: NFC, and case-folded on a case-insensitive filesystem."""
    text = nfc(text)
    return text.casefold() if ci else text


def norm(path: str) -> str:
    p = nfc(path).replace("\\", "/").strip()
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


def matches(path: str, pattern: str, ci: bool = False) -> bool:
    """Does ``path`` fall under ``pattern``? ``ci``: the filesystem is case-insensitive, so case doesn't count."""
    path, pattern = fold(norm(path), ci), fold(norm(pattern), ci)
    if _regex(pattern).match(path):
        return True
    # a bare directory name covers everything beneath it
    return not any(ch in pattern for ch in "*?") and path.startswith(pattern.rstrip("/") + "/")


def in_scope(path: str, scope: list[str], always: list[str] | None = None, ci: bool = False) -> bool:
    if not scope:
        return True
    return any(matches(path, p, ci) for p in [*scope, *(always or [])])


def outside(paths: list[str], scope: list[str], always: list[str] | None = None, ci: bool = False) -> list[str]:
    return [p for p in paths if not in_scope(p, scope, always, ci)]


def control_files(paths: list[str]) -> list[str]:
    """The paths in ``paths`` that are control files (:data:`CONTROL_FILES` minus :data:`CONTROL_EXEMPT`). Case never
    counts, whatever this filesystem does: a ``.Claude/Settings.json`` that lands on main is ``.claude/settings.json``
    in a checkout on Windows or macOS. The exemption is matched with case, so it can't be borrowed that way."""
    return [p for p in paths if any(matches(p, pat, True) for pat in CONTROL_FILES)
            and not any(matches(p, pat, False) for pat in CONTROL_EXEMPT)]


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


def under(path: str, root: str, ci: bool | None = None) -> str | None:
    """``path`` (absolute, or relative to ``root``) relative to ``root`` after resolving symlinks on both sides
    (macOS: ``/var`` is ``/private/var``), NFC-normalised, and ignoring case when the filesystem does; None when
    it is outside ``root``. ``ci`` None: probe ``root``'s filesystem."""
    p = path if os.path.isabs(path) else os.path.join(root, path)
    real, base = nfc(os.path.realpath(p)), nfc(os.path.realpath(root))
    if ci is None:
        ci = case_insensitive(root)
    a, b = (real.casefold(), base.casefold()) if ci else (real, base)
    if os.name == "nt":
        a, b = os.path.normcase(a), os.path.normcase(b)
    try:
        if os.path.commonpath([a, b]) != b:
            return None
    except ValueError:      # different drive on Windows
        return None
    # The tail keeps the caller's spelling where only case differs: Windows' realpath returns the on-disk case
    # ("Src" -> "src"), which would hide a wrong-case path on a case-sensitive folder.
    given, given_root = nfc(os.path.abspath(p)), nfc(os.path.abspath(root))
    if os.path.normcase(given) == os.path.normcase(real) and os.path.normcase(given_root) == os.path.normcase(base):
        real, base = given, given_root
    tail = Path(real).parts[len(Path(base).parts):]   # by components: case folding can change a name's length
    return norm("/".join(tail))


def relative(path: str, root: str, ci: bool | None = None) -> str | None:
    """Repo-relative path for a tool argument (absolute or relative to the worktree), or None if outside."""
    rel = under(path, root, ci)
    return None if rel is None else norm(rel)
