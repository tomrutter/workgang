"""`workgang doctor`: check that everything Workgang needs is in place, and say how to fix what isn't."""
from __future__ import annotations

import importlib.metadata
import os
import posixpath
import shlex
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import auth
from .config import Config

STATIC = Path(__file__).parent / "static"


@dataclass
class Check:
    name: str
    status: str      # "ok" | "warn" | "fail"
    detail: str = ""
    fix: str = ""
    lines: list[str] = field(default_factory=list)   # extra detail lines (a backend's capabilities)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _version(cmd: list[str]) -> str | None:
    exe = shutil.which(cmd[0])
    if not exe:
        return None
    try:
        p = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (p.stdout or p.stderr).strip().splitlines()[0] if (p.stdout or p.stderr).strip() else ""


def _first_word(command: str) -> str:
    try:
        words = shlex.split(command, posix=sys.platform != "win32")
    except ValueError:
        words = command.split()
    return words[0].strip('"') if words else ""


# ---- agent backends and their capabilities (T40 declares them; T42 shows them) ----------------------------
# The value each capability needs for the feature it drives to work in full; anything else is "limited". `interrupt`
# (kill is fine) and `security_profiles` (only trusted-local exists so far) are not features the user loses.
_FULL: dict[str, Any] = {"live_messages": "tool_boundary", "workgang_tools": "native", "tool_gating": "per_call",
                         "transcript": "structured"}
_SKIP = {"interrupt", "security_profiles", "worktree"}


def capability_gaps(caps: Any) -> list[dict[str, Any]]:
    """The features a backend lacks or only partly has: ``capability``, its ``value``, what it ``means`` and what
    Workgang does without it (``effect``), from the documented matrix (``runner.capabilities.FIELDS``)."""
    from .runner.capabilities import FIELDS, cell
    out: list[dict[str, Any]] = []
    for name, (meaning, effect) in FIELDS.items():
        if name in _SKIP:
            continue
        value = getattr(caps, name)
        if name == "usage":     # only the figures a feature depends on (token counts arrive with T43)
            missing = [u for u in ("cost", "context") if u not in value]
            gap, shown = bool(missing), "no " + ", ".join(missing)
            effect = "; ".join(x for x in (
                "spending is unknown, so unattended mode with a USD cap won't start it" if "cost" in missing else "",
                "no handoff to a fresh session when the context fills up" if "context" in missing else "") if x)
        elif name == "efforts":
            gap, shown = not value, "ignored"
        elif name in ("budget_enforcement", "session_identity"):
            gap, shown = value == "none", "none"
        elif isinstance(value, bool):
            gap, shown = not value, "no"
        else:
            gap, shown = value != _FULL.get(name, value), str(value)
        if gap:
            out.append({"capability": name, "value": shown or cell(value), "meaning": meaning.replace("**", ""),
                        "effect": effect})
    return out


def capability_lines(caps: Any) -> list[str]:
    """Two lines for `workgang doctor`: what the backend has, and what it lacks with the consequence."""
    from .runner.capabilities import FIELDS, cell
    gaps = {g["capability"]: g for g in capability_gaps(caps)}
    has = []
    for name in FIELDS:
        if name in gaps:
            continue
        value = getattr(caps, name)
        has.append(name if value is True else f"{name}={cell(value).strip('`')}")
    out = ["has: " + ", ".join(has)]
    out += [f"lacks {g['capability']} ({g['value']}): {g['effect'].replace('`', '')}" for g in gaps.values()]
    return out


def configured_backends(cfg: Any) -> list[dict[str, Any]]:
    """Each configured agent: the default backend, every ``[agents.<name>]`` profile, and ``gate.reviewer_agent``
    when it names a backend that isn't a profile. Keys: ``name``, ``type``, ``roles``, ``capabilities``
    (a ``Capabilities``, or None when the profile is broken) and ``error``."""
    from .runner import default_backend_name, make_backend, profile_backend
    default = default_backend_name(cfg)
    reviewer = str(cfg.get("gate.reviewer_agent") or "").strip() or default
    profiles = {n: p for n, p in (cfg.get("agents") or {}).items() if isinstance(p, dict)}
    out: list[dict[str, Any]] = []

    def entry(name: str, kind: str, build: Any) -> None:
        roles = [r for r, on in (("default", name == default), ("reviewer", name == reviewer and
                                                                bool(cfg.get("gate.reviewer") or
                                                                     cfg.get("gate.reviewer_agent")))) if on]
        try:
            caps, error = build().capabilities(), ""
        except (ValueError, TypeError, KeyError) as e:   # a broken profile: show it, don't crash the doctor
            caps, error = None, str(e)
        out.append({"name": name, "type": kind, "roles": roles, "capabilities": caps, "error": error})

    def default_backend() -> Any:
        return (profile_backend(default, profiles[default], cfg) if default in profiles else None) or \
            make_backend(default if default in ("fake", "claude") else "claude", cfg)

    if default not in profiles:
        entry(default, default if default in ("fake", "claude") else "?", default_backend)
    for name, prof in profiles.items():
        entry(name, str(prof.get("type") or "claude"),
              lambda n=name, p=prof: profile_backend(n, dict(p), cfg) or default_backend())
    if reviewer not in profiles and reviewer != default:
        entry(reviewer, reviewer, lambda: make_backend(reviewer, cfg))
    return out


def backend_checks(cfg: Any) -> list[Check]:
    """One check per configured backend, listing its capabilities; a reviewer that can't review fails."""
    out = []
    for b in configured_backends(cfg):
        label = f"Backend '{b['name']}'"
        about = ", ".join([f"type {b['type']}", *b["roles"]])
        if b["capabilities"] is None:
            out.append(Check(label, "fail", f"{about}: {b['error']}", "Fix the profile in config.toml."))
            continue
        caps = b["capabilities"]
        bad_reviewer = "reviewer" in b["roles"] and not caps.reviewer
        out.append(Check(label, "fail" if bad_reviewer else "ok",
                         about + (" (lacks the reviewer capability)" if bad_reviewer else ""),
                         "Set gate.reviewer_agent to an agent that can review." if bad_reviewer else "",
                         capability_lines(caps)))
    return out


def firewall_hint(port: int, platform: str = sys.platform) -> str:
    """How to let a phone on the same WiFi reach `workgang serve --lan` through this OS's firewall (T109)."""
    if platform == "win32":
        return ("Windows asks to allow Python the first time: tick Private networks only. Or, in an admin "
                f"PowerShell: New-NetFirewallRule -DisplayName Workgang -Direction Inbound -Protocol TCP "
                f"-LocalPort {port} -Profile Private -Action Allow. Your WiFi must be a Private network "
                "(Settings > Network > Wi-Fi > Network profile type).")
    if platform == "darwin":
        return ("macOS asks whether Python may accept incoming connections: choose Allow. Check under System "
                "Settings > Network > Firewall > Options.")
    return (f"If a firewall is on (ufw: `sudo ufw status`), allow the port from your network, for example "
            f"`sudo ufw allow from 192.168.0.0/16 to any port {port} proto tcp`.")


def phone_checks(cfg: Config, platform: str = sys.platform) -> list[Check]:
    """Reaching Workgang from a phone (G4): guard settings that weaken it, and what `serve --lan` would use."""
    from . import lan

    out: list[Check] = []
    hosts = cfg.get("server.allowed_hosts", []) or []
    if "*" in ([hosts] if isinstance(hosts, str) else hosts):
        out.append(Check("Allowed hosts", "warn", 'server.allowed_hosts = ["*"] turns off the DNS-rebinding check',
                         "List the names you use instead, e.g. your Tailscale MagicDNS name."))
    try:
        clients = lan.parse_clients(cfg.get("server.allowed_clients", []))
    except ValueError as e:
        out.append(Check("Allowed clients", "fail", str(e), "Use addresses or CIDR ranges, e.g. 192.168.1.0/24."))
        clients = []
    from .ci import in_ci
    if in_ci():
        return out
    port = int(cfg.get("server.port", 8765) or 8765)
    addr = lan.primary_address()
    if addr and lan.is_private(addr):
        limit = f"; only {', '.join(map(str, clients))} may connect" if clients else ""
        out.append(Check("Phone on the same WiFi", "ok",
                         f"`workgang serve --lan` would listen on http://{addr}:{port}{limit}. "
                         + firewall_hint(port, platform)))
    else:
        out.append(Check("Phone on the same WiFi", "warn",
                         f"no private network address found ({addr or 'no default route'})",
                         "Connect to your home WiFi, or pass `--host <address>` to `workgang serve --lan`."))
    return out


def _os() -> str:
    """The platform name, behind a function so tests can pretend without patching sys.platform (which would
    also change how shutil.which looks for executables on Windows)."""
    return sys.platform


def run_checks(repo: Path, config: Config | None = None) -> list[Check]:
    repo = Path(repo).resolve()
    out: list[Check] = []
    add = out.append

    v = sys.version_info
    add(Check("Python", "ok" if v >= (3, 11) else "fail", f"{v.major}.{v.minor}.{v.micro}",
              "" if v >= (3, 11) else "Install Python 3.11 or newer."))

    git = _version(["git", "--version"])
    if git is None:
        add(Check("git", "fail", "not found", "Install Git (on Windows: Git for Windows) and put it on PATH."))
        return out
    add(Check("git", "ok", git))

    inside = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=str(repo), capture_output=True, text=True,
                            check=False)
    if inside.returncode != 0:
        add(Check("Repository", "fail", f"{repo} is not a git repository", "Run `git init` there, or pass --repo."))
        return out
    add(Check("Repository", "ok", inside.stdout.strip()))

    wg = repo / ".workgang"
    if not (wg / "config.toml").exists():
        add(Check("Project", "warn", "not initialised (no .workgang/config.toml)", "Run `workgang init`."))
    else:
        add(Check("Project", "ok", str(wg / "config.toml")))
    cfg = config or Config.load(repo)

    main = str(cfg.get("git.main_branch", "main"))
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(repo), capture_output=True,
                            text=True, check=False).stdout.strip()
    add(Check("Primary checkout", "ok" if branch == main else "warn", f"on {branch or '(no commits)'}",
              "" if branch == main else f"Keep the primary checkout on {main}: `git switch {main}`. "
                                       "Merges pause while it is elsewhere."))

    wt_root = Path(cfg.get("git.worktree_root") or (Path.home() / ".workgang" / "worktrees" / repo.name))
    try:
        wt_root.mkdir(parents=True, exist_ok=True)
        probe = wt_root / ".workgang-doctor"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        add(Check("Worktree folder", "ok", str(wt_root)))
    except OSError as e:
        add(Check("Worktree folder", "fail", f"{wt_root}: {e}", "Set git.worktree_root to a writable folder."))
    if sys.platform == "win32" and len(str(wt_root)) > 80:
        add(Check("Path length", "warn", f"worktree folder path is {len(str(wt_root))} characters",
                  "Long paths can break some tools on Windows; set git.worktree_root to a short path like C:\\wt."))
    out.extend(posix_limit_checks(wt_root))

    runner = str(cfg.get("claude.runner", "claude"))
    if runner == "claude":
        claude = shutil.which(str(cfg.get("claude.cli_path") or "claude"))
        add(Check("Claude Code", "ok" if claude else "warn", claude or "`claude` not found on PATH",
                  "" if claude else "Install Claude Code, or set claude.cli_path. (The Agent SDK may bundle "
                                    "its own copy; sessions fail fast if none is found.)"))
        try:
            sdk = importlib.metadata.version("claude-agent-sdk")
            add(Check("Claude Agent SDK", "ok", sdk))
        except importlib.metadata.PackageNotFoundError:
            add(Check("Claude Agent SDK", "fail", "not installed", "pip install -e . (or reinstall Workgang)."))
        problem = auth.problem(cfg)
        add(Check("Authentication", "fail" if problem else "ok", problem or auth.describe(cfg),
                  "See README > Authentication." if problem else ""))
    else:
        add(Check("Runner", "warn", f"claude.runner = {runner!r} (no Claude sessions)"))

    for name, prof in (cfg.get("agents") or {}).items():
        if not isinstance(prof, dict) or str(prof.get("type") or "claude") != "cli":   # agents.default is a name
            continue
        from .runner.cli import profile
        cmd = list(profile(prof).get("command") or [])
        exe = shutil.which(cmd[0]) if cmd else None
        add(Check(f"Agent '{name}'", "ok" if exe else "fail", exe or f"`{cmd[0] if cmd else '?'}` not found",
                  "" if exe else "Install that CLI and sign it in, or fix the profile's `command`."))

    out.extend(backend_checks(cfg))
    git_dir = repo / ".git"
    out.extend(sandbox_checks(cfg, share=[wt_root, *([git_dir] if git_dir.is_dir() else [])]))
    if _os() == "darwin":
        out.extend(macos_checks(cfg))

    cmds = [str(c) for c in (cfg.get("gate.commands") or [])]
    cmds += [str(c) for g in (cfg.get("gate.scoped") or []) for c in (g.get("commands") or [])]
    if not cmds:
        add(Check("Merge gate", "warn", "no gate commands", "Set gate.commands to your test command, so merges are "
                                                             "checked."))
    for c in cmds:
        word = _first_word(c)
        found = shutil.which(word) if word else None
        add(Check(f"Gate: {c[:60]}", "ok" if found else "warn", found or f"`{word}` not found on PATH",
                  "" if found else "Install it, or fix gate.commands. The gate fails until it runs."))

    if cfg.get("gate.reviewer"):
        add(Check("Reviewer", "ok", f"on for {', '.join(cfg.get('gate.reviewer_kinds') or [])}"))

    if str(cfg.get("git.land") or "merge") == "pr":
        from .github import GitHubCli
        gh = GitHubCli(repo)
        why = gh.available()
        add(Check("GitHub CLI", "fail" if why else "ok", why or "logged in",
                  "Install gh and run `gh auth login` (or set GH_TOKEN)." if why else ""))
        remote = str(cfg.get("git.remote", "origin"))
        url = subprocess.run(["git", "remote", "get-url", remote], cwd=str(repo), capture_output=True, text=True,
                             check=False).stdout.strip()
        add(Check("Remote", "ok" if url else "fail", url or f"no remote named {remote}",
                  "" if url else f"git remote add {remote} <url>"))

    out.extend(phone_checks(cfg))

    if cfg.get("notify.desktop") or cfg.get("notify.webhook_url") or cfg.get("notify.webhook_url_env"):
        env = str(cfg.get("notify.webhook_url_env") or "")
        if env and not os.environ.get(env):
            add(Check("Notifications", "warn", f"{env} is not set", f"Set {env} to your webhook URL."))
        else:
            add(Check("Notifications", "ok", ", ".join(x for x in (
                "webhook" if (cfg.get("notify.webhook_url") or env) else "",
                "desktop" if cfg.get("notify.desktop") else "") if x)))
        from .notify import topic_problem
        url = (os.environ.get(env, "") if env else "") or str(cfg.get("notify.webhook_url") or "")
        tenv = str(cfg.get("notify.ntfy_token_env") or "")
        if url and (why := topic_problem(url, os.environ.get(tenv, "") if tenv else "")):
            add(Check("Notification topic", "warn", why,
                      "Use a long random topic (`workgang notify --init`) or an ntfy access token "
                      "(notify.ntfy_token_env)."))

    from .ci import in_ci
    if in_ci():   # the optional GitHub Action sets WORKGANG_CI (docs/github-actions.md)
        out.extend(ci_checks(repo, cfg))

    if (STATIC / "index.html").exists():
        add(Check("Web UI", "ok", "built"))
    else:
        node = _version(["node", "--version"])
        add(Check("Web UI", "warn", "not built" + ("" if node else "; Node.js not found"),
                  "Run `python scripts/build_frontend.py` (needs Node.js 20.19+), or install the wheel from CI."))
    return out


# ---- the sandboxed profile (T36) -----------------------------------------------------------------------------
def sandbox_checks(cfg: Any, *, platform: str | None = None, which: Any = shutil.which, run: Any = None,
                   share: list[Path] | None = None) -> list[Check]:
    """Prerequisites of the sandboxed profile, when the config asks for it anywhere: a supported OS, a reachable
    Docker or Podman, ``security.sandbox.image`` (pulled), and agents that can run in it. With ``share`` (the
    worktree root and the repository's git directory) and the image pulled, a probe container checks that the folder is shared with the runtime's VM,
    comes back owned by you and that ``--network none`` holds (T79)."""
    from . import sandbox
    sec = cfg.get("security") or {}
    if not sandbox.wanted(sec):
        return []
    platform = platform or _os()
    run = run or subprocess.run
    out: list[Check] = []
    if platform == "win32":
        return [Check("Sandbox", "fail", sandbox.WINDOWS_REASON,
                      "Use security.profile = \"restricted\" on Windows, or run Workgang on Linux or macOS.")]
    settings = sandbox.settings_from_config(cfg)
    rt, why = sandbox.detect(settings.runtime, which=which, run=run, use_cache=False)
    if rt is None:
        out.append(Check("Sandbox runtime", "fail", why,
                         "Install Docker (Docker Desktop on macOS) or rootless Podman, start it, and check that "
                         "`docker info` (or `podman info`) works without sudo."))
    else:
        out.append(Check("Sandbox runtime", "ok", f"{rt.describe()} at {rt.path}"))
    if not settings.image:
        out.append(Check("Sandbox image", "fail", "security.sandbox.image isn't set",
                         "Build an image with your agent CLI and git installed, and set [security.sandbox] image."))
    elif rt is not None:
        present = sandbox.image_present(rt, settings.image, run=run)
        out.append(Check("Sandbox image", "ok" if present else "warn",
                         settings.image + ("" if present else " is not pulled"),
                         "" if present else f"`{rt.name} pull {settings.image}` (sessions can't pull it without "
                                            "a network)."))
        if present and share:
            for i, folder in enumerate(share):
                out.extend(share_checks(rt, settings, folder, run, network=i == 0))
    for key, ro in (("read_paths", True), ("write_paths", False)):
        for path in getattr(settings, key):
            if not Path(path).expanduser().exists():
                out.append(Check("Sandbox mount", "warn", f"security.sandbox.{key}: {path} doesn't exist",
                                 "Create it or remove it from the list; the container won't start without it."))
    for b in configured_backends(cfg):
        caps = b["capabilities"]
        if caps is not None and "sandboxed" not in caps.security_profiles:
            out.append(Check(f"Sandbox: agent '{b['name']}'", "warn",
                             f"the {b['type']} backend can't run sessions in the sandbox",
                             "Tasks run by it are refused under sandboxed; use an agent CLI profile "
                             "([agents.<name>] type = \"cli\") or set security.kinds/tasks for them."))
    return out


def share_checks(rt: Any, settings: Any, folder: Path, run: Any, network: bool = True) -> list[Check]:
    from . import sandbox
    res = sandbox.check_share(rt, settings.image, folder, run=run, use_cache=False)
    out = [Check("Sandbox shared folder", "fail" if res.problem else "ok",
                 res.problem or f"{folder} is shared with the containers ({res.seconds:.1f}s to start one)",
                 "Session and gate containers can't see the worktrees until this is fixed." if res.problem else "")]
    if not network:
        return out
    if res.isolated is False:
        out.append(Check("Sandbox network", "fail", "a container started with --network none still has a network "
                         "interface", "Check your runtime: security.network = false isn't enforced in its VM."))
    elif res.isolated:
        out.append(Check("Sandbox network", "ok", "--network none leaves only loopback"
                         + (f" inside the {rt.vm} VM" if rt.vm else "")))
    return out


# ---- path length and open files on macOS and Linux (T77) ------------------------------------------------
PATH_MAX_MAC, SOCKET_MAX_MAC = 1024, 104   # bytes; Linux allows 4096 and 108
ROOT_HEADROOM = 300                        # what a worktree's own nesting (node_modules, build dirs) may need


def posix_limit_checks(wt_root: Path, platform: str = sys.platform, nofile: Any = None) -> list[Check]:
    """Warn when the worktree root leaves little room under macOS's path and socket-path limits, and when the
    open-file limit is low and can't be raised. Probes are injectable for the tests."""
    out: list[Check] = []
    if platform == "win32":
        return out
    n = len(str(wt_root).encode("utf-8"))
    path_max = PATH_MAX_MAC if platform == "darwin" else 4096
    sock_max = SOCKET_MAX_MAC if platform == "darwin" else 108
    if n > path_max - ROOT_HEADROOM:
        out.append(Check("Path length", "warn", f"worktree folder path is {n} bytes; the limit is {path_max}",
                         "Set git.worktree_root to a short path such as ~/wt."))
    elif n > sock_max - 40:
        out.append(Check("Socket path length", "warn",
                         f"worktree folder path is {n} bytes; Unix socket paths are limited to {sock_max}",
                         "Tools that create sockets inside a worktree (dev servers, language servers) may fail; "
                         "a shorter git.worktree_root such as ~/wt avoids it."))
    from . import procs
    lim = procs.nofile_limit() if nofile is None else nofile
    if lim is not None:
        soft, hard = lim
        unlimited = -1
        best = procs.WANT_NOFILE if hard in (unlimited, 2 ** 63 - 1) else min(procs.WANT_NOFILE, hard)
        if max(soft, best) < procs.LOW_NOFILE:
            out.append(Check("Open-file limit", "warn", f"{soft} (hard limit {hard})",
                             "Parallel sessions can run out of file handles: raise it (`ulimit -n 4096`, or "
                             "`launchctl limit maxfiles` on macOS)."))
        else:
            out.append(Check("Open-file limit", "ok", f"{soft}" + (f", raised to {best} when Workgang starts"
                                                                   if soft < best else "")))
    return out


# ---- macOS (T78) ----------------------------------------------------------------------------------------
GIT_MIN = (2, 30)   # worktree add/remove/prune, rebase --exec and the merge machinery used here are all older
# where agent CLIs land on a Mac, but that a launcher's PATH (not the login shell's) often lacks
MAC_BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin", "~/.npm-global/bin", "~/.claude/local",
                "~/.volta/bin", "~/.bun/bin")


def _git_version(text: str) -> tuple[int, ...] | None:
    import re
    m = re.search(r"git version (\d+)\.(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def macos_checks(cfg: Config, *, which: Any = shutil.which, run: Any = None, machine: str | None = None,
                 exists: Any = os.path.isfile) -> list[Check]:
    """Checks that matter on a Mac. Every probe is injectable, so the tests run on any OS."""
    import platform as _platform

    def _run(argv: list[str]) -> tuple[int, str]:
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=20, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            return 1, str(e)
        return p.returncode, (p.stdout or "") + (p.stderr or "")

    run = run or _run
    out: list[Check] = []

    git = which("git")
    if git:
        code, text = run([git, "--version"])
        if "xcrun: error" in text or "developer tools" in text.lower():
            out.append(Check("git (macOS)", "fail", "the Xcode Command Line Tools are not installed",
                             "Run `xcode-select --install`, or `brew install git`."))
        else:
            v = _git_version(text)
            src = "Homebrew" if "/homebrew/" in git or git.startswith("/usr/local/") else (
                "Xcode Command Line Tools" if git == "/usr/bin/git" else git)
            if v is None or v < GIT_MIN:
                out.append(Check("git (macOS)", "warn", f"{text.strip() or 'unknown version'} ({src})",
                                 f"Workgang needs git {GIT_MIN[0]}.{GIT_MIN[1]} or newer: `brew install git`, or "
                                 "update the Command Line Tools (`softwareupdate --install -a`)."))
            else:
                out.append(Check("git (macOS)", "ok", f"{v[0]}.{v[1]} from {src}"))

    names = []
    if str(cfg.get("claude.runner", "claude")) == "claude" and not cfg.get("claude.cli_path"):
        names.append(("claude.cli_path", "claude"))
    for name, prof in (cfg.get("agents") or {}).items():
        if isinstance(prof, dict) and str(prof.get("type") or "") == "cli":
            from .runner.cli import profile
            cmd = list(profile(prof).get("command") or [])
            if cmd and os.sep not in cmd[0] and "/" not in cmd[0]:
                names.append((f"agents.{name}.command", cmd[0]))
    for key, exe in names:
        if which(exe):
            continue
        # macOS paths: join with "/" whatever OS runs this (the tests run everywhere)
        found = next((c for c in (posixpath.join(os.path.expanduser(d), exe) for d in MAC_BIN_DIRS) if exists(c)), "")
        if found:
            out.append(Check(f"PATH: {exe}", "warn", f"`{exe}` is at {found}, which isn't on this process's PATH "
                                                    "(started from a launcher or service?)",
                             f"Set {key} to {found}, or add {posixpath.dirname(found)} to PATH for the app that starts "
                             "Workgang (for example in ~/.zprofile, then start it from a login shell)."))

    arch = machine if machine is not None else _platform.machine()
    if arch == "x86_64":
        code, text = run(["sysctl", "-n", "sysctl.proc_translated"])
        if code == 0 and text.strip() == "1":
            out.append(Check("Python architecture", "warn", "x86_64 Python running under Rosetta on Apple silicon",
                             "It works, but slower: install an arm64 Python (`brew install python` or "
                             "`uv python install`) and reinstall Workgang with it."))
        else:
            out.append(Check("Python architecture", "ok", arch))
    elif arch:
        out.append(Check("Python architecture", "ok", arch))
    return out


def ci_checks(repo: Path, cfg: Config) -> list[Check]:
    """What a CI run needs (G2): the things docs/github-actions.md lists as required."""
    out: list[Check] = []
    auth_mode = str(cfg.get("claude.auth", "api_key") or "api_key")
    out.append(Check("CI: authentication", "fail" if auth_mode == "subscription" else "ok", f"claude.auth = {auth_mode}",
                     'A personal claude.ai login is not allowed in CI: use "api_key" with an ANTHROPIC_API_KEY '
                     'secret, or "endpoint".' if auth_mode == "subscription" else ""))
    land, push = str(cfg.get("git.land") or "merge"), bool(cfg.get("git.push_after_merge"))
    lost = land != "pr" and not push
    out.append(Check("CI: landing", "fail" if lost else "ok",
                     f"git.land = {land}" + ("" if land == "pr" else f", push_after_merge = {str(push).lower()}"),
                     'Set git.land = "pr" (recommended) or git.push_after_merge = true, or merged work stays on '
                     "the runner and is lost." if lost else ""))
    caps = cfg.get("caps.unattended") or {}
    capped = bool(caps.get("max_tasks")) and bool(caps.get("max_usd"))
    out.append(Check("CI: caps", "ok" if capped else "warn",
                     f"max_tasks = {caps.get('max_tasks') or 0}, max_usd = {caps.get('max_usd') or 0}",
                     "" if capped else "An unattended CI run needs both caps: set [caps.unattended] or pass "
                     "--max-tasks and --max-usd (the action's max-tasks / max-usd inputs)."))
    token = bool(os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
    out.append(Check("CI: GitHub token", "ok" if token else "warn", "set" if token else "GH_TOKEN is not set",
                     "" if token else "Pass github-token to the action: pull requests and the inbox on GitHub "
                     "need it."))
    shallow = subprocess.run(["git", "rev-parse", "--is-shallow-repository"], cwd=str(repo), capture_output=True,
                             text=True, check=False).stdout.strip() == "true"
    out.append(Check("CI: checkout", "warn" if shallow else "ok", "shallow clone" if shallow else "full history",
                     "Use actions/checkout with fetch-depth: 0, so rebases and merges have the history they need."
                     if shallow else ""))
    return out


def render(checks: list[Check]) -> str:
    marks = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}
    lines = []
    for c in checks:
        lines.append(f"[{marks.get(c.status, c.status)}] {c.name}: {c.detail}")
        lines.extend(f"       {x}" for x in c.lines)
        if c.fix and c.status != "ok":
            lines.append(f"       fix: {c.fix}")
    fails = sum(c.status == "fail" for c in checks)
    warns = sum(c.status == "warn" for c in checks)
    lines.append("")
    lines.append("All good." if not fails and not warns else f"{fails} problem(s), {warns} warning(s).")
    return "\n".join(lines)
