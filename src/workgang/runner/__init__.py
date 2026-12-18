"""Agent backends and the protocol the engine speaks to them (``protocol``), plus the backend registry.

Backend names appear only in this package: the engine asks the registry for a backend by profile and talks
to it through ``protocol.AgentBackend`` (T38; T41 adds the lint that keeps it so)."""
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


def make_runner(name: str) -> Runner:
    """Deprecated (one release): the old ``Runner`` for ``fake`` or ``claude``."""
    if name == "fake":
        from .fake import FakeRunner
        return FakeRunner()
    from .claude import ClaudeRunner
    return ClaudeRunner()


__all__ = ["AgentBackend", "BackendError", "Bridge", "BridgeHost", "Capabilities", "Host", "Mailbox", "RunContext",
           "RunResult", "Runner", "Session", "SessionEvent", "SessionRef", "SessionSpec", "StreamSession", "Summary",
           "Timeouts", "ToolDecision", "UnsupportedOperation", "Usage", "default_backend_name", "drive",
           "make_backend", "make_runner", "profile_backend", "record", "to_result", "unsupported"]
