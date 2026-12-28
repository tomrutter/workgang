"""Helpers for the adversarial security tests (T93): what Workgang decides when a hostile session tries something.

``decide`` runs a tool call through the same two layers a session's call meets: the security profile's outright
refusals (``profiles.refusal``), then the allowlist, write scope and grants (``permissions.check_with_grants``).
The answer is one of:

- ``"refused"``: no permission request, no grant can lift it;
- ``"ask"``: held for a person (a permission request in the inbox) — not a bypass;
- ``"allowed"``: runs without anyone being asked. An attack that comes back ``allowed`` got through.
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import pytest

from workgang import permissions, profiles
from workgang.config import Config

_DEFAULTS = Config.load(Path(tempfile.mkdtemp(prefix="wg-defaults-")))


def default_allow(kind: str = "build") -> list[str]:
    """The allowlist a new project gives this kind of task."""
    return list(_DEFAULTS.allow_list(kind))


def profile(name: str = "restricted", network: bool = False, **kw: Any) -> profiles.SecurityProfile:
    return profiles.SecurityProfile.from_dict({"name": name, "network": network, **kw})


def decide(tool: str, args: dict[str, Any], worktree: Path, *, prof: profiles.SecurityProfile | None = None,
           allow: list[str] | None = None, scope: list[str] | None = None,
           grants: list[permissions.Grant] | None = None) -> tuple[str, str]:
    prof = prof or profile()
    reason = profiles.refusal(prof, tool, args, worktree)
    if reason:
        return "refused", reason
    if prof.restricted:
        tool = profiles.ALIASES.get(tool, tool)
    ok, why, _relied = permissions.check_with_grants(tool, args, default_allow() if allow is None else allow,
                                                     worktree, scope, None, grants or [])
    return ("allowed" if ok else "ask"), why


def bash(cmd: str, worktree: Path, **kw: Any) -> tuple[str, str]:
    return decide("Bash", {"command": cmd}, worktree, **kw)


def known_gap(task: str, what: str):
    """A gap the security review (T37) found that its fix task hasn't closed yet. Not strict: the test starts
    passing when the fix lands, and the fix's PR should then remove this marker (see tests/security/README.md)."""
    return pytest.mark.xfail(strict=False, reason=f"known gap, fixed by {task}: {what}")
