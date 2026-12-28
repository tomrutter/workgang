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
  friends, remote git commands); and forms of allowed tools that run any program or write any file are refused
  (``git rebase --exec``, ``git -c core.pager=...``, ``git log --output=...``, ``GIT_PAGER=...``: see
  ``permissions.exec_risk``), as is a command line it can't see through. Launchers (``uv run``, ``npx``, ``env``,
  ``xargs``, ``sh -c``...) are looked through, so what they run gets the same checks. The network is on by
  default (Tom, T33 Q4). Allowed commands can still reach
  the network, and programs they run can still write anywhere you can: only an OS sandbox enforces that.
* ``sandboxed`` (T36): everything ``restricted`` does, and the agent process runs in an OCI container (Docker or
  rootless Podman, see ``workgang.sandbox``) with only the worktree, the shared git directory (read-only) and the paths in
  ``[security.sandbox]`` mounted, and ``--network none`` when ``security.network = false``. It needs
  ``security.sandbox.image``, a reachable runtime and Linux or macOS: without them a config that asks for it fails
  at start-up ("sandboxed profile unavailable"). Agent CLIs support it; the Claude backend doesn't yet.

Under every profile, a session's tool calls may not name Workgang's own API (the server's port, in a shell command
or in any argument of a web, MCP or unknown tool, T124), run a network client that reads its URLs from a file
(``curl -K``), or run the ``workgang`` CLI; under restricted, browser-automation MCP tools may not open a loopback
address at all. These refusals, like the restricted profile's, come before the allowlist: no grant can lift them.
They read text, so they are a speed bump, not a boundary: the per-run control key (T121) is what stops a session
from approving its own permission requests or waiving its checks.

The write-scope check against the real diff at merge time is a separate policy (``scopes``/the merge gate) and
applies under every profile.
"""
from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

from . import permissions
from .sandbox import DEFAULT_CPUS, DEFAULT_MEMORY, DEFAULT_READ_ONLY, limits_of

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
    sandbox_image: str = ""                      # sandboxed: [security.sandbox] image, runtime, read/write paths
    sandbox_runtime: str = "auto"
    sandbox_read: tuple[str, ...] = ()
    sandbox_write: tuple[str, ...] = ()
    sandbox_memory: str = DEFAULT_MEMORY         # sandboxed: [security.sandbox] memory, cpus, read_only (L3, T127)
    sandbox_cpus: float = DEFAULT_CPUS
    sandbox_read_only: bool = DEFAULT_READ_ONLY

    @property
    def restricted(self) -> bool:
        return self.name in ("restricted", "sandboxed")

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["env"] = list(self.env)
        d["sandbox_read"] = list(self.sandbox_read)
        d["sandbox_write"] = list(self.sandbox_write)
        return d

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "SecurityProfile":
        raw = dict(raw or {})
        return cls(name=str(raw.get("name") or DEFAULT), network=bool(raw.get("network", True)),
                   env=tuple(str(x) for x in raw.get("env") or ()),
                   api_host=str(raw.get("api_host") or "127.0.0.1"), api_port=int(raw.get("api_port") or 8765),
                   sandbox_image=str(raw.get("sandbox_image") or ""),
                   sandbox_runtime=str(raw.get("sandbox_runtime") or "auto"),
                   sandbox_read=tuple(str(x) for x in raw.get("sandbox_read") or ()),
                   sandbox_write=tuple(str(x) for x in raw.get("sandbox_write") or ()),
                   **_limits({"memory": raw.get("sandbox_memory", cls.sandbox_memory),
                              "cpus": raw.get("sandbox_cpus", cls.sandbox_cpus),
                              "read_only": raw.get("sandbox_read_only", cls.sandbox_read_only)}))


def _limits(box: Mapping[str, Any]) -> dict[str, Any]:
    """The sandbox limits of a ``[security.sandbox]``-shaped table as ``SecurityProfile`` fields."""
    memory, cpus, read_only = limits_of(box)
    return {"sandbox_memory": memory, "sandbox_cpus": cpus, "sandbox_read_only": read_only}


def _check_name(where: str, name: Any) -> str:
    if not isinstance(name, str) or name not in PROFILES:
        raise ValueError(f"{where} = {name!r} is not a security profile; use one of {', '.join(AVAILABLE)}")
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
    from . import sandbox
    sandbox.validate(sec.get("sandbox"))
    box = sec.get("sandbox") or {}
    if "image" in box:
        check_image(box["image"])   # T120: never a runtime option
    if sandbox.wanted(sec):
        st = sandbox.status(sandbox.Settings.from_mapping(sec.get("sandbox"), bool(sec.get("network", True))))
        if not st.available:
            raise ValueError(f"security.profile asks for sandboxed: {st.reason}")
    warnings: list[str] = []
    if "profile" not in (user.get("security") or {}):
        warnings.append("security.profile isn't set, so sessions run as trusted-local: with your whole environment "
                        "and Claude Code's own read-only tools unchecked. Set security.profile = \"restricted\" (or "
                        "\"trusted-local\" to keep this and silence the warning) in .workgang/config.toml.")
    # I3 (T127): a planning session picks the kind of every task it proposes, so a kind with a weaker profile is a
    # route a planner could send work down. Proposals are drafts until a person approves them; say what to look for.
    project = str(sec.get("profile", DEFAULT))
    weaker = sorted(k for k, v in (sec.get("kinds") or {}).items() if PROFILES.index(v) < PROFILES.index(project))
    if weaker:
        warnings.append(f"security.kinds gives {', '.join(weaker)} task(s) a weaker profile than security.profile "
                        f"({project}). Planning sessions choose the kind of each task they propose, so check the kind "
                        "of every draft before you approve a plan, or set those kinds per task in [security.tasks].")
    return warnings


# A container image reference as runtimes accept it: [registry[:port]/]name[:tag][@digest]. Deliberately loose about
# the parts, strict about what matters (T120, finding H4): it starts with a letter or digit, so the runtime can't
# read it as an option (``--privileged``), and has no whitespace, control or shell characters.
IMAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,254}")


def check_image(image: Any, where: str = "security.sandbox.image") -> str:
    """``image`` if it is a safe container image name, else ValueError. Called where the config loads
    (:func:`validate`) and again where the image is used (:func:`sandbox_image`)."""
    if not isinstance(image, str) or not image:
        raise ValueError(f"{where} must be an image name such as \"ghcr.io/acme/dev:1.2\"")
    if image.startswith("-"):
        raise ValueError(f"{where} = {image!r} starts with '-', so the container runtime would read it as an "
                         "option; use an image name")
    if any(ch.isspace() or not ch.isprintable() for ch in image):
        raise ValueError(f"{where} = {image!r} contains whitespace or control characters")
    if not IMAGE_RE.fullmatch(image):
        raise ValueError(f"{where} = {image!r} is not an image name: use letters, digits and . _ / : @ + -, "
                         "starting with a letter or digit (at most 255 characters)")
    from .sandbox import image_problem   # T125: and the reference grammar the runtimes use
    if why := image_problem(image):
        raise ValueError(f"{where} = {image!r} {why}")
    return image


def sandbox_image(config: Any) -> str:
    """The configured sandbox image (``security.sandbox.image``), checked again at the point of use, or "" when
    none is set. Whatever starts a container must take the image from here (and put ``--`` before it in the
    runtime's argv where the runtime supports it), never straight from the config."""
    get = getattr(config, "get", lambda _k, _d=None: None)
    image = get("security.sandbox.image")
    return "" if image is None else check_image(image)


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
    box = get("security.sandbox") or {}
    box = box if isinstance(box, Mapping) else {}
    return SecurityProfile(name=name, network=bool(get("security.network", True)),
                           env=tuple(str(x) for x in (get("security.env") or [])),
                           api_host=host, api_port=int(get("server.port") or 8765),
                           sandbox_image=str(box.get("image") or ""),
                           sandbox_runtime=str(box.get("runtime") or "auto"),
                           sandbox_read=tuple(str(x) for x in box.get("read_paths") or ()),
                           sandbox_write=tuple(str(x) for x in box.get("write_paths") or ()),
                           **_limits(box))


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
# Loopback names (and Docker's name for the host), as a word in a command line or a tool's arguments: localhost and
# its subdomains, 127.x in any short form, ::1, IPv4-mapped 127.x, 0.0.0.0, 0x7f..., 2130706433 (T124).
_LOOPBACK = (r"localhost|[\w-]+\.localhost|127(?:\.\d{1,3}){1,3}|0x7f[0-9a-f.x]*|2130706433|::1|"
             r"::ffff:(?:127(?:\.\d{1,3}){3}|7f[0-9a-f]{2}:[0-9a-f]{1,4})|0\.0\.0\.0|host\.docker\.internal|"
             r"ip6-localhost|ip6-loopback")
# browser-automation MCP servers (their tool names): a browser carries your cookies for loopback hosts, whatever
# the port, so these may not open a loopback address at all under restricted
_BROWSER_SERVER = re.compile(r"browser|playwright|puppeteer|chrome|chromium|firefox|webdriver|selenium|devtools|webkit|"
                             r"safari", re.I)


def _browser_tool(tool: str) -> bool:
    """An MCP tool of a browser-automation server (by the server's name), or any MCP tool named ``browser_*``."""
    parts = tool.split("__")
    return len(parts) >= 3 and parts[0] == "mcp" and (bool(_BROWSER_SERVER.search(parts[1]))
                                                      or parts[2].lower().startswith("browser_"))


# tools whose arguments never reach the network: file tools, searches of the worktree, coordination, sub-agents
# (their own tool calls are checked one by one) and Workgang's own MCP tools
_NO_NETWORK_ARGS = (permissions.NO_PROMPT_TOOLS - {"ReadMcpResourceTool", "ListMcpResourcesTool"}) \
    | permissions.WRITE_TOOLS | COORDINATION_TOOLS


def _hosts(profile: SecurityProfile) -> str:
    bind = profile.api_host.strip("[]").lower() if profile.api_host else ""
    return rf"(?:{_LOOPBACK}{'|' + re.escape(bind) if bind else ''})"


def _api_patterns(profile: SecurityProfile) -> list[re.Pattern[str]]:
    port, hosts = int(profile.api_port), _hosts(profile)
    host = rf"(?<![\w.-]){hosts}\.?\]?(?![\w-])"
    return [
        re.compile(rf":0*{port}(?!\d)"),                                    # any host:8765 (also :08765)
        # a loopback or bind host and the port as a separate word anywhere: "nc localhost 8765", "--port 8765",
        # ("127.0.0.1", 8765), {"host": "127.0.0.1", "port": 8765}, "P=8765; curl localhost:$P"
        re.compile(rf"{host}[\s\S]*(?<![\w.]){'0*'}{port}(?![\w.])|(?<![\w.])0*{port}(?![\w.])[\s\S]*{host}", re.I),
        # a loopback or bind host with a port the check can't read: localhost:$P, localhost:%P%, ("localhost", port)
        re.compile(rf"{host}(?::['\"]?(?:\$|%[A-Za-z_])|['\"]\s*,\s*[A-Za-z_][\w.]*\s*[)\]])", re.I),
    ]


def _variable_port(cmd: str, profile: SecurityProfile) -> str:
    """A network client (launched ones included) given a loopback or bind host and a port in a variable
    (``nc 127.0.0.1 $P``, ``telnet localhost %P%``), or ""."""
    host = re.compile(rf"{_hosts(profile)}\.?", re.I)
    for ws in permissions._command_words(cmd):
        name, args = permissions.command_name(ws)
        if name in permissions.NETWORK_COMMANDS | {"socat"} and any(host.fullmatch(a.strip("[]")) for a in args) \
                and any(a.startswith(("$", "%")) for a in args):
            return " ".join(ws)
    return ""


def api_text(tool: str, args: Mapping[str, Any]) -> str:
    """The text of a tool call the API check reads: a shell command, or every argument (nested ones too) of any
    other tool that could reach the network (web tools, other MCP servers, tools Workgang doesn't know)."""
    if tool == "Bash":
        return str(args.get("command", ""))
    if tool in _NO_NETWORK_ARGS or tool.startswith("mcp__workgang__"):
        return ""
    import json
    return json.dumps(dict(args), ensure_ascii=False, default=str)


def targets_api(text: str, profile: SecurityProfile) -> bool:
    """Does a command line or a tool's arguments name Workgang's API: the server's port on any host, a loopback or
    bind host with that port anywhere, or with a port it can't read? A heuristic over text, not a boundary: the
    control key is what guards the API (T121)."""
    return bool(text) and any(p.search(text) for p in _api_patterns(profile))


def names_loopback(text: str, profile: SecurityProfile) -> bool:
    """Does ``text`` name a loopback (or the server's bind) host at all, on any port?"""
    return bool(text) and bool(re.search(rf"(?<![\w.-]){_hosts(profile)}\.?\]?(?![\w-])", text, re.I))


def shell_tool(tool: str, args: Mapping[str, Any] | None) -> bool:
    """A tool that runs a command line: ``Bash``, and any other tool that takes a ``command`` string (Claude Code's
    ``PowerShell`` tool, an MCP server's shell tool). Security finding I4 (T127): the command checks below key on
    what a call does, not on the tool being called ``Bash``. Workgang's own MCP tools are not shells."""
    if tool == "Bash":
        return True
    return (not tool.startswith("mcp__workgang__") and isinstance((args or {}).get("command"), str)
            and tool not in permissions.FILE_TOOLS)


def refusal(profile: SecurityProfile, tool: str, args: Mapping[str, Any], cwd: Any) -> str:
    """Why the profile refuses this call outright (no permission request, no grant can lift it), or ""."""
    if tool != "Bash" and shell_tool(tool, args):   # I4 (T127): another shell gets the same command checks as Bash
        return refusal(profile, "Bash", args, cwd)
    args = dict(args or {})
    cmd = str(args.get("command", "")) if tool == "Bash" else ""
    text = api_text(tool, args)
    if targets_api(text, profile) or (cmd and _variable_port(cmd, profile)):
        return (f"sessions can't call Workgang's own API (port {profile.api_port}); use the Workgang tools, and "
                "leave approvals to the user")
    if cmd and (part := permissions.hidden_target(cmd)):
        return (f"sessions can't run a network client that reads where to connect from a file ({part}): Workgang "
                "can't check it isn't its own API; put the URL on the command line")
    if cmd and (part := permissions.runs_workgang(cmd)):
        return f"sessions can't run the workgang CLI ({part}); use the Workgang tools"
    if not profile.restricted:
        return ""
    if _browser_tool(tool) and names_loopback(text, profile):
        return (f"under the {profile.name} profile a browser tool may not open a loopback address ({tool}): your "
                "browser's cookies for it would come along, whatever the port")
    if cmd and (why := permissions.risky_command(cmd)):
        return (f"the {profile.name} profile refuses forms of commands that can run any program or write any file: "
                f"{why}")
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
    # variables in a write target are expanded as the session would see them: its own (restricted) environment
    if cmd and cwd is not None and (outside := permissions.outside_writes(cmd, cwd, filtered_env(profile))):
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


# ---- what a task's sessions run under, for people (T35) ------------------------------------------------------
def sandbox_status(profile: SecurityProfile) -> Any:
    """``sandbox.Status`` for this profile's settings (cached runtime detection); unavailable unless it is
    ``sandboxed``."""
    from . import sandbox
    if profile.name != "sandboxed":
        return sandbox.Status(False, f"the {profile.name} profile doesn't use the sandbox")
    return sandbox.status(sandbox.settings_of(profile))


def sandbox_enforcing(profile: SecurityProfile, capabilities: Any = None) -> bool:
    """Is an OS sandbox actually confining this profile's sessions? True only for ``sandboxed`` with an image, a
    reachable runtime and a supported OS, and (given ``capabilities``) a backend that runs its sessions in it. The UI
    and API say "sandboxed" only when this is true, never because of the profile's name."""
    if profile.name != "sandboxed":
        return False
    if capabilities is not None and "sandboxed" not in capabilities.security_profiles:
        return False
    return bool(sandbox_status(profile).available)


def _backend_type(engine: Any, task: Any) -> str:
    """``claude``, ``cli``, ``fake`` or another registered type: what runs the task's sessions."""
    from .runner import default_backend_name
    agents = engine.config.get("agents") or {}
    name = str(getattr(task, "agent", "") or "") or default_backend_name(engine.config)
    prof = agents.get(name) if isinstance(agents, Mapping) else None
    if isinstance(prof, Mapping):
        return str(prof.get("type") or "claude")
    return name if name in ("claude", "fake") else "claude"


def _env_view(engine: Any, task: Any, profile: SecurityProfile, backend: str,
              base: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The names (never the values) of the environment variables a session gets."""
    base = dict(os.environ if base is None else base)
    added: list[str] = []          # set explicitly for the session, whatever Workgang's own environment holds
    extra: list[str] = []          # passed through from Workgang's environment when present
    if backend == "claude":
        from . import auth
        extra += claude_env_names(engine.config)
        added += [k for k, v in auth.session_env(engine.config).items() if v]
    elif backend == "cli":
        prof = {}
        try:
            prof = engine.agent_profile(task)
        except (ValueError, KeyError):
            pass
        from .runner.cli import profile as cli_profile
        prof = cli_profile(prof) if prof else {}
        extra += [str(x) for x in (prof.get("pass_env") or [])]
        added += [str(k) for k in (prof.get("env") or {})]
    if not profile.restricted:
        names = sorted({*base, *added})
        return {"all": True, "names": names, "missing": [],
                "note": f"{profile.name}: sessions get Workgang's whole environment"}
    keep = env_names(profile, extra)
    present = {_key(k): k for k in base}
    names = sorted({present[k] for k in keep if k in present} | set(added))
    wanted = [*profile.env, *extra]
    missing = sorted({n for n in wanted if _key(n) not in present and n not in added})
    return {"all": False, "names": names, "missing": missing,
            "note": "only the minimal set, the agent's own credentials and security.env reach the session"}


def effective(engine: Any, task: Any, base_env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """What a task's sessions run under, as the engine resolves it when it starts one (``profiles.for_task``, the
    kind's allowlist, the write scope and the live grants), for ``GET /api/tasks/<id>`` and the task page. Lists
    environment variable names, never values. ``sandboxed`` is true only while a sandbox is enforcing."""
    profile = for_task(engine.config, task)
    backend = _backend_type(engine, task)
    try:
        caps = engine.capabilities_for(task)
    except (ValueError, TypeError, KeyError):
        caps = None
    gating = str(getattr(caps, "tool_gating", "none") if caps is not None else "unknown")
    per_call = gating not in ("none", "unknown")
    supported = caps is not None and profile.name in caps.security_profiles
    box = sandbox_status(profile) if profile.name == "sandboxed" else None
    sandboxed = bool(box is not None and box.available and supported)
    restricted = profile.restricted

    worktree = str(engine.git.worktree_path(task.id))
    scope = list(engine.effective_scope(task))
    if not per_call:
        write_note = ("the agent's tool calls aren't checked one by one; only the merge gate's write-scope check "
                      "on the diff applies" + (" and the agent's own restricted_command flags" if restricted else ""))
    elif restricted:
        write_note = ("file tools and what shell commands visibly write stay inside the worktree; programs those "
                      "commands run can still write anywhere you can")
    else:
        write_note = "file tools stay inside the worktree; shell commands are not confined"
    network_tools = not (restricted and not profile.network)
    if network_tools:
        net_note = "on: web tools, other MCP servers and network commands are allowed when the allowlist allows them"
    else:
        net_note = ("tools off (WebFetch, WebSearch, MCP servers other than Workgang's, curl/wget and friends, "
                    "remote git); allowed commands can still reach the network")
    unchecked = sorted(COORDINATION_TOOLS if restricted else permissions.NO_PROMPT_TOOLS) if per_call else []
    off = (sorted(NETWORK_TOOLS) + ["mcp__* (except mcp__workgang__*)"]) if not network_tools else []
    grants = []
    if hasattr(engine, "list_grants"):
        keys = ("id", "pattern", "tool", "once", "scope", "scope_ref", "kind", "expires_at", "granted_by", "uses")
        grants = [{k: g.get(k) for k in keys} for g in engine.list_grants(task_id=task.id)]
    if sandboxed:
        rt = box.runtime
        sandbox_note = (f"a {rt.name} container confines the session: only the worktree, the shared git directory "
                        "and security.sandbox paths are mounted"
                        + ("" if profile.network else ", with no network"))
    elif profile.name == "sandboxed" and box is not None and not box.available:
        sandbox_note = f"not sandboxed: {box.reason}"
    elif profile.name == "sandboxed":
        sandbox_note = (f"not sandboxed: the {backend} backend can't run sessions in the sandbox "
                        "(agent CLIs can; the Claude backend can't yet)")
    else:
        sandbox_note = "not sandboxed: sessions run as you, with Workgang's checks in front of their tool calls"
    read_view: dict[str, Any] = {"anywhere": True, "paths": [], "note": "sessions may read anything you can read"}
    write_paths = [worktree]
    if sandboxed:
        read_view = {"anywhere": False, "paths": [worktree, *profile.sandbox_read, *profile.sandbox_write],
                     "note": "the container sees the worktree, the shared git directory, the image's own files and "
                             "the security.sandbox paths"}
        write_paths = [worktree, *profile.sandbox_write]
        write_note = ("the container can write only the worktree, the session's own git directory (the repository's "
                      "is read-only), security.sandbox.write_paths and its own discarded filesystem")
        net_note = ("off: the container has no network (--network none)" if not profile.network else
                    "on: the container uses the runtime's default network (set security.network = false to cut it off)")
    return {
        "profile": profile.name,
        "available": profile.name in AVAILABLE or bool(box is not None and box.available),
        "supported_by_agent": supported,
        "agent": str(getattr(task, "agent", "") or ""),
        "backend": backend,
        "tool_gating": gating,
        "sandboxed": sandboxed,
        "sandbox_note": sandbox_note,
        "read": read_view,
        "write": {"paths": write_paths, "scope": scope, "always": list(engine.scope_always()),
                  "shell_checked": per_call and restricted, "note": write_note},
        "network": {"tools": network_tools, "setting": profile.network, "note": net_note},
        "tools": {"allow": list(engine.allow_for(task)), "unchecked": unchecked, "off": off,
                  "checked": per_call},
        "env": _env_view(engine, task, profile, backend, base_env),
        "grants": grants,
        "always_refused": [f"Workgang's own API (port {profile.api_port}) named in any tool call",
                           "network clients that read their URLs from a file (curl -K, wget -i)",
                           "the workgang CLI"] if per_call else [],
    }
