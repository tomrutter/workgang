"""Agent backends and the protocol the engine speaks to them (``protocol``), plus the backend registry.

Backend names appear only in this package: the engine asks the registry for a backend by profile and talks
to it through ``protocol.AgentBackend`` and the backend's declared ``Capabilities`` (T38, T40). The few settings
that depend on what kind of backend a name means (which model it falls back to, what must be set up before it
can start) are answered here too, so that the scheduler never compares backend names or profile types (T41;
``tests/test_backend_contract.py`` lints it)."""
from typing import Any

from .base import Bridge, Mailbox, RunContext, Runner, RunResult
from .host import BridgeHost, to_result
from .protocol import (AgentBackend, BackendError, Capabilities, Host, Session, SessionEvent, SessionRef,
                       SessionSpec, StreamSession, Summary, Timeouts, ToolDecision, UnsupportedOperation, Usage,
                       drive, record, unsupported)


def default_backend_name(config: Any) -> str:
    """The default backend (T38 decision 5): ``agents.default``, else the 0.x alias ``claude.runner = "fake"``,
    else ``claude`` (the built-in profile made from ``[claude]``)."""
    get = getattr(config, "get", lambda _k, _d=None: None)
    name = get("agents.default")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return "fake" if get("claude.runner", "claude") == "fake" else "claude"


def make_backend(name: str, config: Any = None) -> AgentBackend:
    """A backend by name: ``fake``, ``claude``, or an ``[agents.<name>]`` profile of type cli."""
    if name == "fake":
        from .fake import FakeBackend
        return FakeBackend()
    if name == "claude":
        from .claude import ClaudeBackend
        return ClaudeBackend(config)
    prof = (getattr(config, "get", lambda _k, _d=None: None)("agents") or {}).get(name)
    if isinstance(prof, dict):
        backend = profile_backend(name, prof, config)
        if backend is not None:
            return backend
        return make_backend("claude", config)
    raise ValueError(f"unknown agent backend '{name}'")


def profile_backend(name: str, prof: dict[str, Any], config: Any = None) -> AgentBackend | None:
    """The backend for an ``[agents.<name>]`` profile, or None when the profile means the default backend
    (type ``claude``, the default). Type ``fake`` (tests and demos) takes a ``capabilities`` table that declares
    less than the full set."""
    kind = str(prof.get("type") or "claude")
    if kind == "cli":
        from .cli import CliBackend
        return CliBackend(prof, name)
    if kind == "fake":
        from .fake import FAKE_CAPABILITIES, FakeBackend
        caps = Capabilities.from_dict(dict(prof.get("capabilities") or {}), FAKE_CAPABILITIES)
        return FakeBackend(caps, name)
    return None


def backend_kind(name: str, config: Any = None) -> str | None:
    """What kind of backend an agent name means: ``fake``, ``claude`` or ``cli``; None for an unknown name."""
    if name in ("fake", "claude"):
        return name
    prof = (getattr(config, "get", lambda _k, _d=None: None)("agents") or {}).get(name)
    if not isinstance(prof, dict):
        return None
    kind = str(prof.get("type") or "claude")
    return kind if kind in ("fake", "cli") else "claude"


def fallback_model(name: str, config: Any = None) -> str:
    """The model an agent runs when neither the task, its profile nor ``models.kinds`` names one: ``claude.model``
    for backends made from the ``[claude]`` settings (``claude``, ``fake`` and ``type = "claude"`` profiles), ""
    for a CLI agent, which then runs its own default model."""
    if backend_kind(name, config) == "cli":
        return ""
    return str(getattr(config, "get", lambda _k, _d=None: None)("claude.model") or "")


def setup_problem(name: str, config: Any = None) -> str | None:
    """Why the named agent can't start any session with this configuration (for Claude: ``claude.auth`` and
    its key), or None when nothing is known to be missing. CLI agents sign in on their own."""
    if backend_kind(name, config) != "claude":
        return None
    from .. import auth
    return auth.problem(config)


def make_runner(name: str) -> Runner:
    """Deprecated (one release): the old ``Runner`` for ``fake`` or ``claude``."""
    if name == "fake":
        from .fake import FakeRunner
        return FakeRunner()
    from .claude import ClaudeRunner
    return ClaudeRunner()


__all__ = ["AgentBackend", "BackendError", "Bridge", "BridgeHost", "Capabilities", "Host", "Mailbox", "RunContext",
           "RunResult", "Runner", "Session", "SessionEvent", "SessionRef", "SessionSpec", "StreamSession", "Summary",
           "Timeouts", "ToolDecision", "UnsupportedOperation", "Usage", "backend_kind", "default_backend_name", "drive",
           "fallback_model", "make_backend", "make_runner", "profile_backend", "record", "setup_problem", "to_result",
           "unsupported"]
