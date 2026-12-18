"""Security profiles (T33 decision, T34): what a session may do beyond Workgang's per-kind allowlists.

``security.profile`` in ``.workgang/config.toml`` picks the project's profile; ``[security.kinds]`` and
``[security.tasks]`` override it for a task kind or one task. Unknown names fail when the config loads.

* ``trusted-local`` (a config without the key, with a start-up warning): sessions run as you, with your whole
  environment. Today's behaviour.
* ``restricted`` (the default for new projects): every tool call is checked against the allowlist, including the
  read and coordination built-ins Claude Code would run without asking, so nothing a repository's
  ``.claude/settings`` allows counts; sessions may read anywhere but write only inside their worktree (file tools,
  and what a shell command visibly writes or ``cd``s to); only a minimal set of environment variables reaches the
  session, plus the agent's auth variable and the names in ``security.env``; and with ``security.network = false``
  the network tools are off (``WebFetch``, ``WebSearch``, MCP servers other than Workgang's, ``curl``/``wget`` and
  friends, remote git commands). The network is on by default (Tom, T33 Q4). Allowed commands can still reach
  the network, and programs they run can still write anywhere you can: only an OS sandbox enforces that.
* ``sandboxed`` (T36) is a known name but not available yet: a config that asks for it fails at start-up.

Under every profile, a session's shell commands and web fetches may not reach Workgang's own API (the server's
port) or run the ``workgang`` CLI, so a session can't approve its own permission requests or waive its checks.
These refusals, like the restricted profile's, come before the allowlist: no grant can lift them.

The write-scope check against the real diff at merge time is a separate policy (``scopes``/the merge gate) and
applies under every profile.
"""
from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

from . import permissions

PROFILES = ("trusted-local", "restricted", "sandboxed")
AVAILABLE = ("trusted-local", "restricted")
DEFAULT = "trusted-local"            # a config without security.profile
NEW_PROJECT = "restricted"           # what `workgang init` writes

# The environment a restricted session gets (T33 Q3): enough for git, Python and npm to work on every OS.
BASE_ENV = ("PATH", "HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR", "LANG")
WINDOWS_ENV = ("SYSTEMROOT", "COMSPEC", "PATHEXT", "APPDATA", "LOCALAPPDATA")
# Claude Code's own credentials, by claude.auth mode (endpoint and local get theirs from auth.session_env)
CLAUDE_AUTH_ENV = {"api_key": ("ANTHROPIC_API_KEY",), "subscription": ("CLAUDE_CODE_OAUTH_TOKEN",)}
CLAUDE_ENV = ("CLAUDE_CONFIG_DIR",)  # where Claude Code keeps its login and settings

# Built-ins that only coordinate the session's own work (todo lists, deferred-tool lookup, its own background
# shells and sub-tasks, plan mode). Restricted allows them without an allowlist entry; anything else must be listed.
COORDINATION_TOOLS = frozenset({"TodoWrite", "TodoRead", "ToolSearch", "ExitPlanMode", "EnterPlanMode",
                                "TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "TaskStop", "TaskOutput",
                                "BashOutput", "KillShell", "KillBash"})
# newer names checked as the allowlist entry they correspond to
ALIASES = {"Agent": "Task", "NotebookRead": "Read"}
NETWORK_TOOLS = frozenset({"WebFetch", "WebSearch"})


@dataclass(frozen=True)
class SecurityProfile:
    name: str = DEFAULT
    network: bool = True                         # restricted: false turns the network tools off
    env: tuple[str, ...] = ()                    # restricted: extra variable names passed to sessions
    api_host: str = "127.0.0.1"                  # where Workgang's API listens (refused under every profile)
    api_port: int = 8765

    @property
    def restricted(self) -> bool:
        return self.name in ("restricted", "sandboxed")

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["env"] = list(self.env)
        return d

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "SecurityProfile":
        raw = dict(raw or {})
        return cls(name=str(raw.get("name") or DEFAULT), network=bool(raw.get("network", True)),
                   env=tuple(str(x) for x in raw.get("env") or ()),
                   api_host=str(raw.get("api_host") or "127.0.0.1"), api_port=int(raw.get("api_port") or 8765))


def _check_name(where: str, name: Any) -> str:
    if not isinstance(name, str) or name not in PROFILES:
        raise ValueError(f"{where} = {name!r} is not a security profile; use one of {', '.join(AVAILABLE)}")
    if name not in AVAILABLE:
        raise ValueError(f"{where} = {name!r}: the sandboxed profile is not available in this version of Workgang "
                         "(it arrives with T36); use restricted or trusted-local")
    return name


def validate(data: Mapping[str, Any], user: Mapping[str, Any]) -> list[str]:
    """Check the ``[security]`` table of a merged config (``data``; ``user`` is the file as written). Raises
    ValueError on an unknown or unavailable profile name or a malformed setting; returns start-up warnings."""
    sec = data.get("security") or {}
    if not isinstance(sec, Mapping):
        raise ValueError("[security] must be a table")
    _check_name("security.profile", sec.get("profile", DEFAULT))
    for key in ("kinds", "tasks"):
        table = sec.get(key) or {}
        if not isinstance(table, Mapping):
            raise ValueError(f"security.{key} must be a table, e.g. {{ build = \"restricted\" }}")
        for k, v in table.items():
            _check_name(f"security.{key}.{k}", v)
    env = sec.get("env") or []
    if not isinstance(env, list) or not all(isinstance(x, str) and x.strip() for x in env):
        raise ValueError("security.env must be a list of environment variable names, e.g. [\"DATABASE_URL\"]")
    if bad := [x for x in env if "=" in x]:
        raise ValueError(f"security.env lists names, not values: {bad[0].split('=', 1)[0]!r}")
    if not isinstance(sec.get("network", True), bool):
        raise ValueError("security.network must be true or false")
    warnings: list[str] = []
    if "profile" not in (user.get("security") or {}):
        warnings.append("security.profile isn't set, so sessions run as trusted-local: with your whole environment "
                        "and Claude Code's own read-only tools unchecked. Set security.profile = \"restricted\" (or "
                        "\"trusted-local\" to keep this and silence the warning) in .workgang/config.toml.")
    return warnings


def for_task(config: Any, task: Any = None) -> SecurityProfile:
    """The profile a task's sessions run under: ``security.tasks.<id>``, else ``security.kinds.<kind>``, else
    ``security.profile``, else trusted-local."""
    get = getattr(config, "get", lambda _k, _d=None: None)
    name = str(get("security.profile") or DEFAULT)
    if task is not None:
        kinds = get("security.kinds") or {}
        tasks = get("security.tasks") or {}
        name = str(tasks.get(getattr(task, "id", "")) or kinds.get(str(getattr(task, "kind", ""))) or name)
    host = str(get("server.host") or "127.0.0.1")
    return SecurityProfile(name=name, network=bool(get("security.network", True)),
                           env=tuple(str(x) for x in (get("security.env") or [])),
                           api_host=host, api_port=int(get("server.port") or 8765))


def of(spec: Any) -> SecurityProfile:
    """The profile in a ``SessionSpec`` (the engine resolves it); trusted-local when the spec has none."""
    return SecurityProfile.from_dict(getattr(spec, "security", None) or {})


# ---- environment ----------------------------------------------------------------------------------------
def _key(name: str) -> str:
    return name.upper() if os.name == "nt" else name     # Windows variable names ignore case


def env_names(profile: SecurityProfile, extra: tuple[str, ...] | list[str] = ()) -> set[str]:
    """The variable names a restricted session gets (normalised for the OS)."""
    names = [*BASE_ENV, *(WINDOWS_ENV if os.name == "nt" else ()), *profile.env, *extra]
    return {_key(n) for n in names if n}


def filtered_env(profile: SecurityProfile, extra: tuple[str, ...] | list[str] = (),
                 base: Mapping[str, str] | None = None) -> dict[str, str]:
    """A complete environment for a subprocess: everything under trusted-local, the allowed names under
    restricted."""
    base = dict(os.environ if base is None else base)
    if not profile.restricted:
        return base
    keep = env_names(profile, extra)
    return {k: v for k, v in base.items() if _key(k) in keep}


def blanked_env(profile: SecurityProfile, extra: tuple[str, ...] | list[str] = (),
                base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Overrides for a launcher that merges them over Workgang's own environment (the Agent SDK does): every
    variable a restricted session may not see, set to "". Empty under trusted-local."""
    base = dict(os.environ if base is None else base)
    if not profile.restricted:
        return {}
    keep = env_names(profile, extra)
    return {k: "" for k in base if _key(k) not in keep}


def claude_env_names(config: Any) -> tuple[str, ...]:
    """What Claude Code itself needs from the environment under the configured ``claude.auth`` mode."""
    get = getattr(config, "get", lambda _k, _d=None: None)
    mode = str(get("claude.auth", "api_key") or "api_key")
    return (*CLAUDE_AUTH_ENV.get(mode, ()), *CLAUDE_ENV)


# ---- tool refusals no grant can lift ----------------------------------------------------------------------
_LOOPBACK = r"(?:localhost|127(?:\.\d{1,3}){3}|\[?::1\]?|0\.0\.0\.0|\[?::\]?)"


def _api_pattern(profile: SecurityProfile) -> re.Pattern[str]:
    host = re.escape(profile.api_host.strip("[]").lower()) if profile.api_host else "localhost"
    port = int(profile.api_port)
    # any host:port with the API's port ("http://box:8765", "localhost:8765"), or a loopback/bind host
    # followed by the port as in ("127.0.0.1", 8765)
    return re.compile(rf":{port}(?!\d)|(?:{_LOOPBACK}|{host})['\"]?\s*,\s*{port}(?!\d)", re.I)


def targets_api(text: str, profile: SecurityProfile) -> bool:
    """Does a command line or URL name Workgang's API (the server's port)?"""
    return bool(text) and bool(_api_pattern(profile).search(text))


def refusal(profile: SecurityProfile, tool: str, args: Mapping[str, Any], cwd: Any) -> str:
    """Why the profile refuses this call outright (no permission request, no grant can lift it), or ""."""
    args = dict(args or {})
    cmd = str(args.get("command", "")) if tool == "Bash" else ""
    url = str(args.get("url") or "") if tool == "WebFetch" else ""
    if targets_api(cmd or url, profile):
        return (f"sessions can't call Workgang's own API (port {profile.api_port}); use the Workgang tools, and "
                "leave approvals to the user")
    if cmd and (part := permissions.runs_workgang(cmd)):
        return f"sessions can't run the workgang CLI ({part}); use the Workgang tools"
    if not profile.restricted:
        return ""
    if not profile.network:
        if tool in NETWORK_TOOLS:
            return f"{tool} is off: the {profile.name} profile has the network tools off (security.network)"
        if tool.startswith("mcp__") and not tool.startswith("mcp__workgang__"):
            return f"MCP servers other than Workgang's are off under the {profile.name} profile (security.network)"
        if cmd and (part := permissions.network_command(cmd)):
            return f"network commands are off under the {profile.name} profile (security.network): {part}"
    if tool in permissions.WRITE_TOOLS and cwd is not None:
        target = next((args[k] for k in ("file_path", "notebook_path", "path") if isinstance(args.get(k), str)), None)
        if target is not None and not permissions.inside(target, cwd):
            return f"the {profile.name} profile writes only inside the task worktree: {target}"
    if cmd and cwd is not None and (outside := permissions.outside_writes(cmd, cwd)):
        return (f"the {profile.name} profile writes only inside the task worktree; this command writes or moves to "
                f"{outside[0]}")
    return ""


@dataclass
class GuardedHost:
    """A ``Host`` with a security profile in front of its ``check_tool``: the profile's refusals first, then (under
    restricted) the coordination built-ins, then the host's own decision (allowlist and grants). Everything else
    is the wrapped host's."""
    host: Any
    profile: SecurityProfile
    cwd: Any = None
    refused: list[tuple[str, str]] = field(default_factory=list)   # (tool, reason) of every outright refusal

    def check_tool(self, tool: str, args: dict[str, Any]) -> Any:
        from .runner.protocol import ToolDecision
        reason = refusal(self.profile, tool, args, self.cwd)
        if reason:
            self.refused.append((tool, reason))
            return ToolDecision(False, reason)
        if self.profile.restricted:
            if tool in COORDINATION_TOOLS:
                return ToolDecision(True, f"{self.profile.name}: coordination tool")
            tool = ALIASES.get(tool, tool)
        return self.host.check_tool(tool, args)

    async def ask(self, questions: list[dict[str, Any]], context: str, source: str) -> Any:
        return await self.host.ask(questions, context, source)

    def signal(self, kind: str, payload: dict[str, Any]) -> str:
        return self.host.signal(kind, payload)

    def outcome(self) -> str | None:
        return self.host.outcome()

    def parked(self) -> bool:
        return self.host.parked()

    def reopen(self) -> str:
        return self.host.reopen()

    def __getattr__(self, name: str) -> Any:     # bridge, role... of the wrapped host
        return getattr(self.__dict__["host"], name)


def guard(host: Any, spec: Any, capabilities: Any = None, backend: str = "") -> GuardedHost:
    """``host`` behind the spec's security profile. With ``capabilities``, refuses (``UnsupportedOperation``) a
    profile the backend doesn't declare in ``security_profiles``."""
    profile = of(spec)
    if capabilities is not None and profile.name not in capabilities.security_profiles:
        from .runner.protocol import unsupported
        raise unsupported(backend or "agent", f"the {profile.name} security profile", "security_profiles")
    if isinstance(host, GuardedHost):
        return host
    return GuardedHost(host, profile, getattr(spec, "cwd", None))
